"""Free, no-API-key extraction engine.

Digital PDF -> read the embedded text layer (pdftotext).
Scanned PDF / image -> OCR (Tesseract), then the same parser.
Fields are pulled out with patterns for Indian invoices (GSTIN, IFSC, INR amounts),
and each field gets a confidence: lower when it came from OCR, 0 when not found.
Same output schema as the Gemini engine, so the rest of the pipeline doesn't care.
"""
import os
import re
import subprocess
import tempfile
import time

BUYER_GSTIN = "29AAACN7788Q1Z9"
MONEY = r"\d{1,3}(?:,\d{2,3})*\.\d{2}"
GSTIN = r"\b\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9]\b"


def _money(s):
    return float(s.replace(",", ""))


def _text(file_bytes, filename):
    """Return (text, is_scanned)."""
    with tempfile.TemporaryDirectory() as td:
        ext = filename.lower().rsplit(".", 1)[-1]
        src = os.path.join(td, "in." + ext)
        with open(src, "wb") as f:
            f.write(file_bytes)
        if ext == "pdf":
            txt = subprocess.run(["pdftotext", "-layout", src, "-"], capture_output=True,
                                 text=True, timeout=60).stdout
            if len(txt.strip()) > 30:
                return txt, False
            subprocess.run(["pdftoppm", "-r", "300", "-png", "-f", "1", "-l", "2", src,
                            os.path.join(td, "pg")], check=True, timeout=120)
            imgs = sorted(p for p in os.listdir(td) if p.startswith("pg"))
        else:
            imgs = [os.path.basename(src)]
        out = []
        for im in imgs:
            out.append(subprocess.run(["tesseract", os.path.join(td, im), "-", "--psm", "6"],
                                      capture_output=True, text=True, timeout=120).stdout)
        return "\n".join(out), True


def _find(pattern, text, flags=re.I):
    m = re.search(pattern, text, flags)
    return m.group(1).strip() if m else None


def parse(text, scanned):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    hi = 0.80 if scanned else 0.97
    x = {"line_items": [], "currency": "INR", "is_scanned": scanned}

    x["vendor_name"] = re.sub(r"\s{2,}.*", "", lines[0]).strip() if lines else None
    gst = [g for g in re.findall(GSTIN, text.upper()) if g != BUYER_GSTIN]
    x["vendor_gstin"] = gst[0] if gst else None
    x["invoice_number"] = _find(r"(?:Invoice\s*(?:No|Number|#)|Ref)\s*[.:#]?\s*([A-Z0-9][A-Z0-9/\-]{2,})", text)
    x["invoice_date"] = _find(r"(?:Invoice\s*Date|Dated|Date)\s*[:]?\s*(\d{1,2}[-/ ][A-Za-z]{3,9}[-/ ]\d{4}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})", text)
    x["due_date"] = _find(r"Due\s*Date\s*[:]?\s*(\d{1,2}[-/ ][A-Za-z]{3}[-/ ]\d{4})", text)
    x["po_number"] = _find(r"\b(PO[-\s]?\d{4}[-\s]?\d{3,4})\b", text)
    x["vendor_bank_account"] = _find(r"A/?c\.?\s*(?:No\.?)?\s*[:]?\s*(\d{9,18})", text)
    x["vendor_ifsc"] = _find(r"IFSC\s*[:]?\s*([A-Z]{4}0[A-Z0-9]{6})", text)

    sub = tax = total = None
    for l in lines:
        vals = re.findall(MONEY, l)
        if not vals:
            continue
        low = l.lower()
        last = _money(vals[-1])
        if re.search(r"\btotal\b|amount payable|grand total|balance due", low):
            total = last
        elif "subtotal" in low or "sub total" in low or "taxable value" in low:
            sub = last
        elif re.search(r"\b(gst|igst|cgst|sgst|tax)\b", low):
            tax = (tax or 0) + last
        else:
            desc = re.split(r"\s{2,}|\s+(?:Rs\.?|INR)\s", l)[0].strip()
            nums = [_money(v) for v in vals]
            qty = _find(r"\s{2,}(\d{1,5})\s{2,}", l)
            x["line_items"].append({"description": desc, "quantity": float(qty) if qty else None,
                                    "unit_price": nums[-2] if len(nums) >= 2 else None,
                                    "amount": nums[-1]})
    x["subtotal"] = sub if sub is not None else (
        round(sum(i["amount"] for i in x["line_items"]), 2) if x["line_items"] else None)
    x["tax_amount"] = tax
    x["tax_description"] = "GST" if tax else None
    x["total_amount"] = total

    x["field_confidence"] = {k: (hi if x.get(k) else 0.0) for k in
                             ["vendor_name", "invoice_number", "invoice_date", "po_number", "total_amount"]}
    notes = ["Scanned document read with OCR." if scanned else "Digital PDF; text layer read directly."]
    if re.search(r"bank (account|details) (has |have )?changed|new bank", text, re.I):
        notes.append("Invoice says the vendor's bank account has changed.")
    if not x["po_number"]:
        notes.append("No PO reference found.")
    if re.search(r"reminder|copy|duplicate", text, re.I):
        notes.append("Document is labelled as a reminder/copy.")
    x["extraction_notes"] = " ".join(notes)
    return x


def extract(file_bytes, filename):
    t0 = time.time()
    text, scanned = _text(file_bytes, filename)
    if not text.strip():
        raise RuntimeError("No readable text found (blank or unreadable document).")
    data = parse(text, scanned)
    return data, {"model": "built-in reader (" + ("OCR" if scanned else "PDF text") + ")",
                  "latency_ms": int((time.time() - t0) * 1000), "attempts": 1}
