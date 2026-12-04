"""Built-in reader: free, no API key, deterministic, layout-aware.

How it reads an invoice
1. Get every word with its position on the page:
   - digital PDF  -> pdfplumber word boxes (exact text, confidence 100)
   - scan / photo -> Tesseract TSV word boxes (+ per-word OCR confidence), after
                     straightening the page and evening out the lighting.
2. Group words into lines, then find LABELS from the synonym lists in config.py
   ("Invoice No", "Bill No", "Grand Total", "A/c", ...).
3. For each label take the nearest value to the RIGHT on the same line, or directly
   BELOW it, that has the right shape for the field (an amount, a date, a GSTIN...).
4. Confidence comes from evidence: value shape valid + label found (+ OCR word
   confidence for scans), minus a penalty when a checksum or format fails.

Same output schema as the Gemini engine, so the pipeline doesn't care who read it.
"""
import difflib
import io
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import time

import config
import validators as V


class ExtractionError(Exception):
    pass


FIELDS = ["vendor_name", "vendor_gstin", "invoice_number", "invoice_date", "due_date", "po_number",
          "vendor_bank_account", "vendor_ifsc", "subtotal", "tax_amount", "total_amount"]
MONEY_FIELDS = {"subtotal", "tax_amount", "total_amount"}

# --------------------------------------------------------------------------- label index
_DROP = re.compile(r"[.:;,|()\[\]{}]")


def _lab(t):
    """Normalise a token for label matching: 'No.' -> 'no', 'P.O.' -> 'po', 'A/c:' -> 'a/c'."""
    return _DROP.sub("", t.lower()).strip("-")


_SYN = {}          # tuple(tokens) -> [(field, rank)]
for _f, _syns in config.FIELD_LABELS.items():
    for _rank, _s in enumerate(_syns):
        _key = tuple(t for t in (_lab(x) for x in _s.replace("#", " # ").split()) if t)
        _SYN.setdefault(_key, []).append((_f, _rank))
_SYN_LENS = sorted({len(k) for k in _SYN}, reverse=True)


# --------------------------------------------------------------------------- 1. words
def _split_glued(w):
    """'Ref:INV-1' -> 'Ref:' + 'INV-1';  'Invoice#' -> 'Invoice' + '#'."""
    t = w["text"]
    m = re.match(r"^([A-Za-z][A-Za-z./]*[:#])(\S+)$", t)
    if not m and len(t) > 1 and t.endswith("#"):
        m = re.match(r"^(.*)(#)$", t)
    if not m:
        return [w]
    a, b = m.group(1), m.group(2)
    cut = w["x0"] + (w["x1"] - w["x0"]) * len(a) / len(t)
    return [dict(w, text=a, x1=cut), dict(w, text=b, x0=cut)]


def _pdf_words(file_bytes):
    """Returns (words, page_sizes, page_count) from the PDF text layer."""
    import pdfplumber
    try:
        pdf = pdfplumber.open(io.BytesIO(file_bytes))
        pages = pdf.pages
        page_count = len(pages)
    except Exception as e:
        name = type(e).__name__.lower() + " " + str(e).lower()
        if "password" in name or "encrypt" in name:
            raise ExtractionError("The PDF is password-protected, so it can't be read. Ask the vendor "
                                  "for an unprotected copy.")
        raise ExtractionError("This file is not a readable PDF (corrupt or truncated).")
    words, sizes = [], []
    try:
        for pno, page in enumerate(pages[:config.MAX_PAGES]):
            sizes.append((float(page.width), float(page.height)))
            for w in page.extract_words(extra_attrs=["size"]):
                words.append({"text": w["text"], "x0": w["x0"], "x1": w["x1"], "top": w["top"],
                              "bottom": w["bottom"], "conf": 100.0, "page": pno, "size": w["size"]})
    except Exception as e:
        name = type(e).__name__.lower() + " " + str(e).lower()
        if "password" in name or "encrypt" in name:
            raise ExtractionError("The PDF is password-protected, so it can't be read.")
        raise ExtractionError(f"The PDF is damaged and its pages can't be read ({type(e).__name__}).")
    finally:
        try:
            pdf.close()
        except Exception:
            pass
    return words, sizes, page_count


def _render_pdf_pages(file_bytes, n_pages, dpi=300):
    """PDF pages -> PIL images. pdftoppm (poppler) if present, else pdfplumber/pypdfium2."""
    from PIL import Image
    if shutil.which("pdftoppm"):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "in.pdf")
            with open(src, "wb") as f:
                f.write(file_bytes)
            subprocess.run(["pdftoppm", "-r", str(dpi), "-png", "-f", "1", "-l", str(n_pages), src,
                            os.path.join(td, "pg")], check=True, timeout=180, capture_output=True)
            files = sorted(p for p in os.listdir(td) if p.startswith("pg"))
            return [Image.open(os.path.join(td, p)).copy() for p in files]
    import pdfplumber
    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
        return [p.to_image(resolution=dpi).original.copy() for p in pdf.pages[:n_pages]]


def _skew_angle(img):
    """Small-angle deskew: try angles and keep the one with the sharpest text rows."""
    import numpy as np
    from PIL import Image
    w, h = img.size
    scale = 700 / max(w, 1)
    small = img.resize((max(1, int(w * scale)), max(1, int(h * scale))))
    ink = small.point(lambda p: 255 if p < 140 else 0)
    best, best_score = 0.0, -1
    for ang in np.arange(-6, 6.01, 0.25):
        prof = np.asarray(ink.rotate(float(ang), resample=Image.BILINEAR, fillcolor=0),
                          dtype=np.float32).sum(axis=1)
        score = float(((prof[1:] - prof[:-1]) ** 2).sum())
        if score > best_score:
            best, best_score = float(ang), score
    return best


def _preprocess(img):
    """Grayscale, upright (EXIF), lighting flattened, straightened. Returns (img, angle)."""
    import numpy as np
    from PIL import Image, ImageFilter, ImageOps
    img = ImageOps.exif_transpose(img).convert("L")
    if img.width < 1700:                              # small photos: upscale for Tesseract
        f = 1700 / img.width
        img = img.resize((int(img.width * f), int(img.height * f)), Image.LANCZOS)
    elif img.width > 3000:
        f = 3000 / img.width
        img = img.resize((int(img.width * f), int(img.height * f)), Image.LANCZOS)
    # Uneven lighting: divide by a heavily blurred copy (the "background").
    small = img.resize((max(1, img.width // 8), max(1, img.height // 8)))
    bg = small.filter(ImageFilter.GaussianBlur(6)).resize(img.size, Image.BILINEAR)
    a = np.asarray(img, dtype=np.float32)
    b = np.maximum(np.asarray(bg, dtype=np.float32), 1)
    img = Image.fromarray(np.clip(a / b * 240, 0, 255).astype(np.uint8))
    angle = _skew_angle(img)
    if abs(angle) >= 0.25:
        img = img.rotate(angle, resample=Image.BICUBIC, expand=True, fillcolor=255)
    return img, angle


def _ocr(img, pno):
    if not shutil.which("tesseract"):
        raise ExtractionError("This is a scanned/photo invoice and the OCR engine (Tesseract) is not "
                              "installed here.")
    img, angle = _preprocess(img)
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "p.png")
        img.save(p)
        out = subprocess.run(["tesseract", p, "stdout", "--psm", "6", "tsv"], capture_output=True,
                             text=True, timeout=180).stdout
    words = []
    for row in out.splitlines()[1:]:
        c = row.split("\t")
        if len(c) < 12 or c[0] != "5" or not c[11].strip():
            continue
        conf = float(c[10])
        if conf < 0:
            continue
        left, top, w, h = (int(v) for v in c[6:10])
        words.append({"text": c[11].strip(), "x0": left, "x1": left + w, "top": top, "bottom": top + h,
                      "conf": conf, "page": pno, "size": h,
                      "line_key": (pno, int(c[2]), int(c[3]), int(c[4]))})
    return words, img.size, angle


def load_words(file_bytes, filename):
    """-> dict(words, sizes, scanned, page_count, pages_read, angle)"""
    ext = (filename or "").lower().rsplit(".", 1)[-1]
    if ext == "pdf":
        words, sizes, page_count = _pdf_words(file_bytes)
        if sum(1 for w in words if re.search(r"[A-Za-z0-9]", w["text"])) >= 5:
            return {"words": words, "sizes": sizes, "scanned": False, "page_count": page_count,
                    "pages_read": len(sizes), "angle": 0.0}
        n = min(page_count, config.MAX_PAGES) or 1
        try:
            images = _render_pdf_pages(file_bytes, n)
        except Exception as e:
            raise ExtractionError(f"Could not render the scanned PDF for OCR ({type(e).__name__}).")
    elif ext in ("png", "jpg", "jpeg", "webp", "tif", "tiff"):
        from PIL import Image
        try:
            img = Image.open(io.BytesIO(file_bytes))
            img.load()
        except Exception:
            raise ExtractionError("This image file is damaged or not a real image.")
        images, page_count = [img], 1
    else:
        raise ExtractionError(f"Unsupported file type '.{ext}'.")
    words, sizes, angles = [], [], []
    for pno, img in enumerate(images[:config.MAX_PAGES]):
        w, size, ang = _ocr(img, pno)
        words += w
        sizes.append(size)
        angles.append(ang)
    return {"words": words, "sizes": sizes, "scanned": True, "page_count": page_count,
            "pages_read": len(sizes), "angle": max(angles, key=abs) if angles else 0.0}


# --------------------------------------------------------------------------- 2. lines
def build_lines(words, scanned):
    words = [p for w in words for p in _split_glued(w)]
    lines = []
    if scanned:                                   # trust Tesseract's own line grouping
        groups = {}
        for w in words:
            groups.setdefault(w["line_key"], []).append(w)
        for ws in groups.values():
            lines.append(ws)
    else:                                         # cluster PDF words by vertical position
        for w in sorted(words, key=lambda w: (w["page"], (w["top"] + w["bottom"]) / 2)):
            mid = (w["top"] + w["bottom"]) / 2
            h = max(w["bottom"] - w["top"], 1)
            if lines and lines[-1][0]["page"] == w["page"]:
                last = lines[-1]
                lmid = statistics.median((x["top"] + x["bottom"]) / 2 for x in last)
                if abs(mid - lmid) <= 0.45 * h:
                    last.append(w)
                    continue
            lines.append([w])
    out = []
    for ws in lines:
        ws = sorted(ws, key=lambda w: w["x0"])
        out.append({"page": ws[0]["page"], "top": min(w["top"] for w in ws),
                    "bottom": max(w["bottom"] for w in ws),
                    "h": statistics.median(w["bottom"] - w["top"] for w in ws) or 1,
                    "words": ws, "text": " ".join(w["text"] for w in ws)})
    out.sort(key=lambda l: (l["page"], l["top"]))
    for i, l in enumerate(out):
        l["idx"] = i
        l["hits"] = _label_hits(l)
    return out


def _label_hits(line):
    """Longest-match label scan. Each hit: dict(start, end, fields={field: rank})."""
    toks = [(i, _lab(w["text"])) for i, w in enumerate(line["words"])]
    toks = [(i, t) for i, t in toks if t]
    hits, j = [], 0
    while j < len(toks):
        for L in _SYN_LENS:
            key = tuple(t for _, t in toks[j:j + L])
            if len(key) == L and key in _SYN:
                ws = line["words"][toks[j][0]:toks[j + L - 1][0] + 1]
                hits.append({"start": toks[j][0], "end": toks[j + L - 1][0] + 1,
                             "fields": {f: r for f, r in _SYN[key]},
                             "x0": ws[0]["x0"], "x1": ws[-1]["x1"], "label": " ".join(w["text"] for w in ws)})
                j += L
                break
        else:
            j += 1
    return hits


# --------------------------------------------------------------------------- 3. values
_SKIP_TOK = re.compile(r"^[#:\-–.|/]*$|^(no|nos|number|num)\.?:?$", re.I)


def _windows(ws, kmax=3):
    """Yield (joined_text, used_words, k) over consecutive tokens, nearest first."""
    ws = [w for w in ws if not _SKIP_TOK.match(w["text"])]
    for i in range(len(ws)):
        for k in range(1, kmax + 1):
            if i + k > len(ws):
                break
            part = ws[i:i + k]
            yield "".join(w["text"] for w in part).strip(",;:.()[]").lstrip("#:"), part, k


def _is_id(s, min_digits=1):
    return (3 <= len(s) <= 25 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9/\-_.]*[A-Za-z0-9]", s)
            and sum(c.isdigit() for c in s) >= min_digits
            and not (V.parse_date(s) and V.DATE_RE.fullmatch(s)) and not V.GSTIN_RE.match(s.upper()))


def _value(field, ws, line_text):
    """Find a value of the right shape among words ws. -> (value, used_words, assembled, note)"""
    text = " ".join(w["text"] for w in ws)
    if not ws:
        return None
    if field in MONEY_FIELDS:
        found = V.amounts_in(text)
        good = [a for a in found if a[2]]
        if not good and field == "tax_amount":
            if "%" in line_text or re.search(r"[CSIU]GST", line_text, re.I):
                good = found
        elif not good:
            good = found
        if not good:
            return None
        val, raw, _ = good[-1]                    # amounts sit in the right-most column
        used = [w for w in ws if w["text"] in raw or raw.endswith(w["text"])] or ws[-1:]
        return val, used, False, None
    if field in ("invoice_date", "due_date"):
        iso = V.parse_date(text)
        if not iso:
            return None
        return iso, ws[:3], False, None
    for s, part, k in _windows(ws, 3 if field != "invoice_number" else 2):
        u = s.upper()
        if field == "vendor_gstin":
            if len(u) == 15 and V.gstin_format_ok(u):
                return u, part, k > 1, None
            fixed = V.gstin_repair(u) if len(u) == 15 else None
            if fixed:
                return fixed, part, k > 1, f"OCR-repaired GSTIN {u} -> {fixed} (checksum confirms)"
            shaped = V.gstin_positional(u) if len(u) == 15 else None
            if shaped:
                return shaped, part, k > 1, f"GSTIN read as {u}; cleaned to {shaped} but checksum fails"
        elif field == "vendor_bank_account":
            if re.fullmatch(r"\d{9,18}", s):
                return s, part, k > 1, None
        elif field == "vendor_ifsc":
            if V.ifsc_valid(u):
                return u, part, k > 1, None
            fixed = V.ifsc_repair(u)
            if fixed:
                return fixed, part, k > 1, f"OCR-repaired IFSC {u} -> {fixed}"
        elif field == "invoice_number":
            if _is_id(s) and not V.ifsc_valid(u):
                return s, part, k > 1, None
        elif field == "po_number":
            if _is_id(s, min_digits=3):
                return s, part, k > 1, None
    return None


def _right_words(line, hit):
    nxt = [h["start"] for h in line["hits"] if h["start"] >= hit["end"]]
    stop = min(nxt) if nxt else len(line["words"])
    return line["words"][hit["end"]:stop]


def _below_words(lines, line, hit):
    i = line["idx"] + 1
    if i >= len(lines) or lines[i]["page"] != line["page"]:
        return []
    nl = lines[i]
    if nl["top"] - line["bottom"] > 2.5 * line["h"]:
        return []
    h = line["h"]
    ws = [w for w in nl["words"] if hit["x0"] - 2 * h <= w["x0"] <= hit["x1"] + 4 * h]
    if any(hh for hh in nl["hits"] if ws and hh["x0"] <= ws[0]["x0"] < hh["x1"]):
        return []                                  # the thing below is another label
    return ws


def _ocr_factor(ws):
    confs = [w["conf"] for w in ws if w.get("conf") is not None]
    return (sum(confs) / len(confs) / 100) if confs else 1.0


def _confidence(evidence, ws, scanned, assembled=False, extra=0.0):
    """0.55 for a value of the right shape, +0.40 if its label is on the same line
    (+0.32 if directly below), -0.05 if stitched from split OCR tokens, then scaled by
    mean OCR word confidence for scans. Capped at 0.99."""
    c = 0.55 + {"right": 0.40, "below": 0.32, "pattern": 0.0, "master": 0.40}[evidence]
    c += extra - (0.05 if assembled else 0)
    if scanned:
        c *= _ocr_factor(ws)
    return round(max(0.0, min(0.99, c)), 2)


def _pick_labelled(field, lines, scanned, prefer_last=False):
    """Best labelled candidate for one field across the document."""
    cands = []
    for line in lines:
        for hit in line["hits"]:
            if field not in hit["fields"]:
                continue
            for evidence, ws in (("right", _right_words(line, hit)), ("below", _below_words(lines, line, hit))):
                r = _value(field, ws, line["text"])
                if r:
                    val, used, assembled, note = r
                    order = line["idx"] if prefer_last else -line["idx"]
                    score = (evidence == "right", -hit["fields"][field], order)
                    cands.append((score, val, evidence, used + line["words"][hit["start"]:hit["end"]],
                                  assembled, note, hit["label"], line["text"]))
                    break
    if not cands:
        return None
    cands.sort(key=lambda c: c[0], reverse=True)
    _, val, evidence, used, assembled, note, label, line_text = cands[0]
    return {"value": val, "evidence": evidence, "words": used, "assembled": assembled, "note": note,
            "label": label, "line": line_text}


def _pattern_gstins(lines):
    """Every GSTIN-shaped string on the page (joining OCR-split tokens), buyer's excluded."""
    out = []
    for line in lines:
        for s, part, k in _windows(line["words"], 3):
            u = s.upper()
            if len(u) != 15:
                continue
            g = u if V.gstin_format_ok(u) else (V.gstin_repair(u) or V.gstin_positional(u))
            if not g:
                continue
            if g == config.BUYER_GSTIN or V.gstin_pan(g) == V.gstin_pan(config.BUYER_GSTIN):
                continue
            out.append((g, part, k > 1, line))
    return out


# --------------------------------------------------------------------------- line items
_DESC = {"description", "particulars", "item", "items", "details", "service", "services", "product",
         "goods", "desc"}
_QTY = {"qty", "quantity", "nos", "hrs", "hours"}
_RATE = {"rate", "price", "unit", "mrp"}
_AMT = {"amount", "total", "value"}
_HSN = {"hsn", "sac", "hsn/sac", "code"}


def _header_columns(line):
    toks = [_lab(w["text"]) for w in line["words"]]
    if not (_DESC & set(toks)) or not (_AMT & set(toks)):
        return None
    phrases, cur = [], [line["words"][0]]
    for w in line["words"][1:]:
        if w["x0"] - cur[-1]["x1"] < 1.2 * line["h"]:
            cur.append(w)
        else:
            phrases.append(cur)
            cur = [w]
    phrases.append(cur)
    cols = []
    for ph in phrases:
        ts = {_lab(w["text"]) for w in ph}
        role = ("desc" if ts & _DESC else "qty" if ts & _QTY else "rate" if ts & _RATE
                else "amount" if ts & _AMT else "hsn" if ts & _HSN else "other")
        cols.append({"role": role, "x0": ph[0]["x0"], "x1": ph[-1]["x1"]})
    return cols if any(c["role"] == "amount" for c in cols) else None


def _stop_line(line):
    """End of the item table: a subtotal/tax/total/bank label that carries a number
    ('TAX INVOICE' in a repeated letterhead has a tax label but no amount)."""
    fs = {f for h in line["hits"] for f in h["fields"]}
    if not fs & {"subtotal", "total_amount", "tax_amount", "vendor_bank_account", "vendor_ifsc"}:
        return False
    return not _header_columns(line) and bool(re.search(r"\d", line["text"]))


def _line_items(lines):
    items = []
    hdr = next((l for l in lines if _header_columns(l)), None)
    if hdr:
        cols = _header_columns(hdr)
        page, skipping = hdr["page"], False
        header_pages = {l["page"] for l in lines if _header_columns(l)}
        for line in lines[hdr["idx"] + 1:]:
            if line["page"] != page:               # table runs onto the next page:
                page = line["page"]                # skip its letterhead until the repeated header
                skipping = page in header_pages
            if _header_columns(line):
                skipping = False
                continue
            if skipping:
                continue
            if _stop_line(line):
                break
            if re.search(r"continued|page \d", line["text"], re.I):
                continue
            row = {"desc": [], "qty": [], "rate": [], "amount": [], "hsn": [], "other": []}
            for w in line["words"]:
                if not re.search(r"\d", w["text"]) and any(c["role"] == "desc" for c in cols):
                    row["desc"].append(w["text"])  # words without digits are description text
                    continue
                cx = (w["x0"] + w["x1"]) / 2
                col = min(cols, key=lambda c: 0 if c["x0"] <= cx <= c["x1"] else min(abs(cx - c["x0"]), abs(cx - c["x1"])))
                row[col["role"]].append(w["text"])
            amt = V.parse_amount(" ".join(row["amount"])) if row["amount"] else None
            desc = " ".join(row["desc"]).strip()
            if amt is None:
                if desc and items and not any(row[k] for k in ("qty", "rate")):
                    items[-1]["description"] += " " + desc
                continue
            items.append({"description": desc or None,
                          "quantity": V.parse_amount(" ".join(row["qty"])) if row["qty"] else None,
                          "unit_price": V.parse_amount(" ".join(row["rate"])) if row["rate"] else None,
                          "amount": amt})
        return items
    # No table header (letter-style invoice): lines with text on the left and a money
    # amount on the right, between the header block and the first total/tax line.
    meta = {"invoice_number", "invoice_date", "po_number", "due_date"}
    start = max((l["idx"] for l in lines if {f for h in l["hits"] for f in h["fields"]} & meta), default=-1)
    for line in lines[start + 1:]:
        if _stop_line(line):
            break
        found = [a for a in V.amounts_in(line["text"]) if a[2]]
        if not found:
            continue
        desc = re.split(r"\s+(?:Rs\.?|INR|₹)?\s*[\d,]+\.\d{2}\b|\s+(?:Rs\.?|INR|₹)\s*\d", line["text"])[0].strip()
        if not re.search(r"[A-Za-z]{3,}", desc):
            continue
        items.append({"description": desc, "quantity": None, "unit_price": None, "amount": found[-1][0]})
    return items


# --------------------------------------------------------------------------- vendor name
def _vendor_master():
    import db
    return db.vendors()


def _resolve_vendor(gstin, gstin_ok, lines, sizes, scanned):
    """GSTIN -> vendor master name. Else fuzzy match the header block. Else largest text.
    -> (name, how, why, words, printed_name, printed_words): the printed name is kept separately so
    the rules can spot an invoice headed with one company's name but another's GSTIN."""
    vendors = _vendor_master()
    pname, pwords, phow, pwhy, pmaster = _header_name(lines, sizes, vendors)
    if gstin and gstin_ok:
        v = next((v for v in vendors if V.norm_id(v["gstin"]) == gstin), None)
        how = f"resolved from GSTIN {gstin} via vendor master"
        if not v:
            v = next((v for v in vendors if V.gstin_pan(v["gstin"]) == V.gstin_pan(gstin)), None)
            how = f"resolved from the PAN inside GSTIN {gstin}"
        if v:
            return v["vendor_name"], "master", how, [], pname, pwords
    if phow == "fuzzy":
        return pmaster, "fuzzy", pwhy, pwords, pname, pwords
    return pname, ("header" if pname else None), (pwhy if pname else None), pwords, pname, pwords


def _header_name(lines, sizes, vendors):
    """The vendor name as printed in the header: best fuzzy match to a master vendor, else the
    largest non-title text. -> (text, words, 'fuzzy'|'header'|None, why, matched master name)."""
    page_h = sizes[0][1] if sizes else 1000
    header = [l for l in lines if l["page"] == 0 and l["top"] < 0.33 * page_h][:12]
    best = (0, None, None)
    for line in header:
        ws = line["words"]
        for v in vendors:
            target = V.norm_name(v["vendor_name"])
            n = len(target.split())
            for i in range(len(ws)):
                for k in (n, n + 1, n + 2):
                    if i + k > len(ws):
                        continue
                    r = difflib.SequenceMatcher(None, V.norm_name(" ".join(w["text"] for w in ws[i:i + k])),
                                                target).ratio()
                    if r > best[0]:
                        best = (r, v, ws[i:i + k])
    if best[0] >= config.NAME_MATCH_MIN:
        printed = " ".join(w["text"] for w in best[2])
        return printed, best[2], "fuzzy", f"header text matches vendor master ({best[0]:.0%})", best[1]["vendor_name"]
    # Unknown vendor: biggest text in the header that isn't a document title.
    title = re.compile(r"invoice|bill|gstin|receipt|reminder|copy|tax|original|credit|note", re.I)
    cands = [l for l in header if not title.search(l["text"]) and re.search(r"[A-Za-z]{3}", l["text"])
             and config.BUYER_NAME.lower() not in l["text"].lower()]
    if not cands:
        return None, [], None, None, None
    top = max(cands, key=lambda l: (statistics.median(w["size"] for w in l["words"]), -l["top"]))
    name = re.split(r"\s{2,}|\s\|\s", top["text"])[0].strip(" ,|")
    return name, top["words"], "header", "largest text in the header (vendor not in master)", None


# --------------------------------------------------------------------------- parse
def parse(doc):
    lines = build_lines(doc["words"], doc["scanned"])
    if not lines:
        raise ExtractionError("No readable text found (blank page or unreadable scan).")
    scanned = doc["scanned"]
    text = "\n".join(l["text"] for l in lines)
    x = {"is_scanned": scanned}
    conf, ev = {}, {}

    total_line = None
    for f in ["invoice_number", "invoice_date", "due_date", "po_number", "vendor_bank_account", "vendor_ifsc",
              "subtotal", "total_amount"]:
        c = _pick_labelled(f, lines, scanned, prefer_last=f in MONEY_FIELDS)
        if c and f == "total_amount":
            total_line = c["line"]
        if c:
            x[f] = c["value"]
            conf[f] = _confidence(c["evidence"], c["words"], scanned, c["assembled"],
                                  extra=-0.05 if c["note"] else 0.0)
            ev[f] = f"label '{c['label']}' → value {'on the same line' if c['evidence'] == 'right' else 'below'}"
            if c["assembled"]:
                ev[f] += " (joined split OCR tokens)"
            if c["note"]:
                ev[f] += f"; {c['note']}"
        else:
            x[f] = None

    # Pattern-only fallbacks for IDs with a fixed shape.
    if x.get("vendor_ifsc") is None:
        for line in lines:
            m = re.search(r"\b[A-Z]{4}0[A-Z0-9]{6}\b", line["text"])
            if m:
                x["vendor_ifsc"], conf["vendor_ifsc"] = m.group(0), _confidence("pattern", line["words"], scanned)
                ev["vendor_ifsc"] = "IFSC-shaped code, no label"
                break
    if x.get("po_number") is None:
        m = re.search(r"\bPO[-/ ]?\d{4}[-/ ]?\d{3,4}\b", text)
        if m:
            x["po_number"] = re.sub(r"\s", "-", m.group(0))
            conf["po_number"] = _confidence("pattern", [], scanned)
            ev["po_number"] = "PO-shaped reference, no label"
    if x.get("invoice_date") is None:
        iso = V.parse_date(text)
        if iso:
            x["invoice_date"], conf["invoice_date"] = iso, _confidence("pattern", [], scanned)
            ev["invoice_date"] = "first date on the page, no label"

    # GSTIN: labelled first, otherwise any GSTIN-shaped string that isn't the buyer's.
    g = _pick_labelled("vendor_gstin", lines, scanned)
    if g and (g["value"] == config.BUYER_GSTIN or V.gstin_pan(g["value"]) == V.gstin_pan(config.BUYER_GSTIN)):
        g = None
    if g:
        gst, gws, gev, gas, gnote = g["value"], g["words"], g["evidence"], g["assembled"], g["note"]
    else:
        pats = _pattern_gstins(lines)
        gst, gws, gev, gas, gnote = (pats[0][0], pats[0][1], "pattern", pats[0][2], None) if pats else (None,) * 5
    x["vendor_gstin"] = gst
    if gst:
        ok = V.gstin_valid(gst)
        conf["vendor_gstin"] = _confidence(gev, gws, scanned, gas, extra=0.30 if ok else -0.30)
        ev["vendor_gstin"] = ("labelled" if gev != "pattern" else "GSTIN-shaped, no label") + \
            ("; checksum OK" if ok else "; CHECKSUM FAILS") + (f"; {gnote}" if gnote else "")

    # Tax: every line carrying a tax label; a 'total tax' line wins over summing parts.
    tax_lines, total_tax = [], None
    for line in lines:
        th = [h for h in line["hits"] if "tax_amount" in h["fields"]]
        if not th or any(set(h["fields"]) & {"subtotal", "total_amount"} for h in line["hits"]):
            continue
        r = _value("tax_amount", line["words"][th[0]["end"]:], line["text"])
        if not r:
            continue
        tax_lines.append({"label": " ".join(w["text"] for w in line["words"][th[0]["start"]:th[0]["end"]]),
                          "line": line["text"], "amount": r[0], "words": r[1] + line["words"][:th[0]["end"]]})
        if th[0]["fields"].get("tax_amount", 99) <= 2:      # 'total tax' / 'total gst' / 'tax amount'
            total_tax = r[0]
    if tax_lines:
        x["tax_amount"] = total_tax if total_tax is not None else round(sum(t["amount"] for t in tax_lines), 2)
        allw = [w for t in tax_lines for w in t["words"]]
        conf["tax_amount"] = _confidence("right", allw, scanned)
        ev["tax_amount"] = "tax line(s): " + "; ".join(t["label"] for t in tax_lines)
        x["tax_description"] = " + ".join(re.sub(r"\s*(Rs\.?|INR|₹)?\s*[\d,]+(\.\d+)?\s*$", "", t["line"]).strip()
                                          for t in tax_lines)
    else:
        x["tax_amount"], x["tax_description"] = None, None
    x["tax_type"] = V.tax_type_from_text(" ".join(t["line"] for t in tax_lines))

    x["line_items"] = _line_items(lines)

    # Cross-field evidence: subtotal + tax = total raises confidence in all three.
    base = x.get("subtotal") if x.get("subtotal") is not None else (
        sum(i["amount"] for i in x["line_items"]) if x["line_items"] else None)
    if base is not None and x.get("tax_amount") is not None and x.get("total_amount") is not None \
            and abs(base + x["tax_amount"] - x["total_amount"]) <= config.MATH_SLACK_INR:
        for f in ("subtotal", "tax_amount", "total_amount"):
            if f in conf:
                conf[f] = round(min(0.99, conf[f] + 0.04), 2)

    name, how, why, nws, printed, pws = _resolve_vendor(
        x["vendor_gstin"], bool(x["vendor_gstin"]) and V.gstin_valid(x["vendor_gstin"]), lines, doc["sizes"], scanned)
    x["vendor_name"] = name
    x["vendor_name_printed"] = printed
    x["vendor_name_printed_conf"] = round(0.95 * (_ocr_factor(pws) if scanned else 1), 2) if printed else 0.0
    if name:
        if how == "master":
            conf["vendor_name"] = round(min(0.98, conf.get("vendor_gstin", 0.9)), 2)
        elif how == "fuzzy":
            r = difflib.SequenceMatcher(None, V.norm_name(" ".join(w["text"] for w in nws)), V.norm_name(name)).ratio()
            conf["vendor_name"] = round(0.95 * r * (_ocr_factor(nws) if scanned else 1), 2)
        else:
            conf["vendor_name"] = _confidence("pattern", nws, scanned, extra=0.05)
        ev["vendor_name"] = why

    x["field_confidence"] = {f: (conf.get(f, 0.0) if x.get(f) not in (None, "") else 0.0) for f in FIELDS}
    x["field_evidence"] = {f: ev[f] for f in FIELDS if f in ev and x.get(f) not in (None, "")}
    x["field_source"] = {f: "local" for f in FIELDS if x.get(f) not in (None, "")}
    x["currency"] = V.detect_currency(text, total_line)
    credit = bool(re.search(r"credit\s*(note|memo)", text, re.I)) or (x.get("total_amount") or 0) < 0
    x["document_type"] = "credit_note" if credit else "invoice"
    confs = [w["conf"] for w in doc["words"] if w.get("conf") is not None]
    x["read_quality"] = round(sum(confs) / len(confs) / 100, 2) if scanned and confs else 1.0
    x["is_invoice"] = credit or bool(re.search(r"\b(invoice|bill)\b", text, re.I)) or \
        (x.get("invoice_number") is not None and x.get("total_amount") is not None)

    notes = ["Scanned/photo document read with OCR." if scanned else "Digital PDF; text layer read directly."]
    if doc.get("page_count", 1) > doc.get("pages_read", 1):
        notes.append(f"Document has {doc['page_count']} pages; read the first {doc['pages_read']}.")
    if scanned and abs(doc.get("angle", 0)) >= 0.25:
        notes.append(f"Page straightened by {doc['angle']:.1f}°.")
    if re.search(r"bank (account|details) (has |have )?changed|new bank|change (of|in) bank", text, re.I):
        notes.append("Invoice says the vendor's bank account has changed.")
    if not x.get("po_number"):
        notes.append("No PO reference found.")
    if re.search(r"reminder|copy|duplicate", text, re.I):
        notes.append("Document is labelled as a reminder/copy.")
    if gnote:
        notes.append(gnote + ".")
    x["extraction_notes"] = " ".join(notes)
    return x


def extract(file_bytes, filename):
    t0 = time.time()
    doc = load_words(file_bytes, filename)
    data = parse(doc)
    ocr = [w["conf"] for w in doc["words"]] if doc["scanned"] else []
    return data, {"model": "built-in reader (" + ("OCR" if doc["scanned"] else "PDF text") + ")",
                  "engine": "built-in", "latency_ms": int((time.time() - t0) * 1000), "attempts": 1,
                  "page_count": doc["page_count"], "pages_read": doc["pages_read"],
                  "ocr_mean_conf": round(sum(ocr) / len(ocr), 1) if ocr else None}
