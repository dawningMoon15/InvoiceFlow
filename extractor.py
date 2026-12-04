"""Extraction engines other than the built-in reader:

- Gemini (optional, free AI Studio key): reads the PDF/image and returns JSON.
- Hybrid (default when a key exists): built-in reader first; the AI is called only
  when the document is a scan, a required field is missing, or a critical field is
  low-confidence. The two readings are then merged field by field and any
  disagreement on a money/identity field is surfaced as ENGINE_CONFLICT.
- Offline backup: replays the known-correct extraction for the bundled samples.

The AI's ONLY job is reading. It never decides anything - rules in pipeline.py do.
"""
import base64
import json
import os
import time
import urllib.error
import urllib.request

import config
import local_extractor
import validators as V
from local_extractor import FIELDS, ExtractionError  # noqa: F401  (re-exported)

API = "https://generativelanguage.googleapis.com/v1beta"

PROMPT = """You are an accounts-payable data extraction engine. Read this vendor invoice
(it may be a clean PDF, a poor-quality scan or a phone photo) and extract the fields below.

Rules:
- Copy values exactly as printed. Do NOT invent or infer values that are not on the document.
- If a field is not present or unreadable, return null for it.
- vendor = the company that ISSUED the invoice (not the "Bill to" buyer).
- vendor_gstin = the issuer's GSTIN, not the buyer's.
- Amounts: plain numbers, no currency symbols or commas (e.g. 118590.00).
- Dates: as printed.
- po_number: only if a purchase order / order reference is explicitly printed. Otherwise null.
- If line items are bundled into one line, return that single line.
- subtotal: only if a pre-tax subtotal / taxable value is printed. Otherwise null.
- tax_amount: total of all tax lines (e.g. CGST + SGST). If tax is not shown separately, null.
- tax_description: the tax line labels as printed (e.g. "CGST 9% + SGST 9%").
- vendor_bank_account / vendor_ifsc: the account the vendor asks to be paid into.
- is_invoice: false if this document is not an invoice/bill/credit note at all.
- document_type: "credit_note" if the document is a credit note / credit memo, "invoice" for an
  invoice or bill, "other" for anything else.
- currency: the ISO code of the currency the amounts are in (e.g. INR, USD), as printed.
- field_confidence: your confidence 0.0-1.0 that each value is correct (0 for null fields).
- extraction_notes: one or two short sentences on anything unusual (scan quality, notes
  printed on the invoice such as a bank account change, missing fields, etc.).
Return only JSON."""

_num = {"type": "NUMBER", "nullable": True}
_str = {"type": "STRING", "nullable": True}
SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "vendor_name": _str, "vendor_gstin": _str, "vendor_bank_account": _str,
        "vendor_ifsc": _str, "invoice_number": _str, "invoice_date": _str,
        "due_date": _str, "po_number": _str, "currency": _str,
        "line_items": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "description": _str, "quantity": _num, "unit_price": _num, "amount": _num}}},
        "subtotal": _num, "tax_amount": _num, "tax_description": _str, "total_amount": _num,
        "is_scanned": {"type": "BOOLEAN"}, "is_invoice": {"type": "BOOLEAN"},
        "document_type": {"type": "STRING", "enum": ["invoice", "credit_note", "other"]},
        "field_confidence": {"type": "OBJECT", "properties": {k: {"type": "NUMBER"} for k in FIELDS}},
        "extraction_notes": _str,
    },
    "required": ["vendor_name", "invoice_number", "total_amount", "line_items",
                 "field_confidence", "is_scanned", "is_invoice"],
}


def mime_for(filename):
    ext = filename.lower().rsplit(".", 1)[-1]
    return {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg",
            "jpeg": "image/jpeg", "webp": "image/webp"}.get(ext, "application/pdf")


def _post(url, key, body, timeout=90):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "x-goog-api-key": key})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _get(url, key, timeout=10):
    req = urllib.request.Request(url, headers={"x-goog-api-key": key})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


# --------------------------------------------------------------------------- model check
def list_models(api_key):
    """Model ids available to this key (ListModels endpoint)."""
    out, token = [], None
    for _ in range(10):
        url = f"{API}/models?pageSize=200" + (f"&pageToken={token}" if token else "")
        resp = _get(url, api_key)
        out += [m["name"].split("/", 1)[-1] for m in resp.get("models", [])
                if "generateContent" in m.get("supportedGenerationMethods", ["generateContent"])]
        token = resp.get("nextPageToken")
        if not token:
            break
    return out


def _http_detail(e):
    """Google's own error message from an HTTPError body, if there is one."""
    try:
        body = e.read().decode(errors="ignore")
    except Exception:
        return ""
    try:
        return json.loads(body)["error"]["message"][:240]
    except Exception:
        return body[:240]


def probe_model(api_key, model):
    """One-token generateContent call: does this model actually serve requests for this key?
    -> (True | False | None, detail). None = transient (rate limit / network): model exists."""
    body = {"contents": [{"parts": [{"text": "ping"}]}], "generationConfig": {"maxOutputTokens": 1}}
    try:
        _post(f"{API}/models/{model}:generateContent", api_key, body, timeout=20)
        return True, ""
    except urllib.error.HTTPError as e:
        detail = _http_detail(e)
        if e.code == 429 or e.code >= 500:
            return None, f"HTTP {e.code}: {detail}"
        return False, f"HTTP {e.code}: {detail}"
    except Exception as e:
        return None, type(e).__name__


def _flash_candidates(models):
    """Text-capable Flash models, newest version first ('lite' variants last)."""
    import re
    skip = ("tts", "image", "audio", "live", "embedding", "native")

    def version(m):
        nums = re.findall(r"\d+(?:\.\d+)?", m)
        return float(nums[0]) if nums else 0.0
    flash = [m for m in models if m.startswith("gemini") and "flash" in m and not any(s in m for s in skip)]
    return sorted(flash, key=lambda m: ("lite" in m, "preview" in m or "exp" in m, -version(m)))


def resolve_model(api_key, preferred):
    """Pick a model that really answers for this key.
    ListModels alone isn't enough: Google keeps retired models listed but returns 404 to new keys.
    -> (model or None, status True/False/None, message for the sidebar)."""
    try:
        models = list_models(api_key)
    except urllib.error.HTTPError as e:
        if e.code in (400, 401, 403):
            return None, False, f"The Gemini API key was rejected (HTTP {e.code}). Check GEMINI_API_KEY."
        return preferred, None, f"Couldn't verify the Gemini model (HTTP {e.code}); will try {preferred}."
    except Exception as e:
        return preferred, None, f"Couldn't reach Gemini to verify the model ({type(e).__name__}); will try {preferred}."
    cands = [preferred] + [m for m in ["gemini-flash-latest"] + _flash_candidates(models)
                           if m in models and m != preferred]
    first_err = None
    for m in cands[:6]:
        ok, detail = probe_model(api_key, m)
        if ok is None and m == preferred:
            return m, None, f"Model {m} is listed but busy right now ({detail}); AI calls may retry."
        if ok:
            if m == preferred:
                return m, True, f"Model {m} ready."
            reason = "retired for new keys" if first_err and "no longer available" in first_err else "not served"
            return m, True, f"Using {m} ('{preferred}' is {reason} for this key)."
        first_err = first_err or detail
    return None, False, f"No Gemini model answered for this key ({first_err}). AI fallback is off."


def check_model(api_key, model):
    """Back-compatible wrapper: -> (ok, message)."""
    _, ok, msg = resolve_model(api_key, model)
    return ok, msg


# --------------------------------------------------------------------------- Gemini
def normalise_ai(data):
    """Bring the model's JSON into the same shape and units as the built-in reader."""
    x = {k: data.get(k) for k in FIELDS}
    for f in ("invoice_date", "due_date"):
        x[f] = V.parse_date(x[f]) if x[f] else None
    for f in ("subtotal", "tax_amount", "total_amount"):
        x[f] = V.parse_amount(x[f]) if x[f] not in (None, "") else None
    for f in ("vendor_gstin", "vendor_ifsc"):
        x[f] = V.norm_id(x[f]) or None
    if x.get("vendor_bank_account"):
        x["vendor_bank_account"] = "".join(c for c in str(x["vendor_bank_account"]) if c.isdigit()) or None
    for f in ("vendor_name", "invoice_number", "po_number"):
        x[f] = str(x[f]).strip() if x.get(f) not in (None, "") else None
    items = []
    for i in data.get("line_items") or []:
        items.append({"description": i.get("description"),
                      "quantity": V.parse_amount(i.get("quantity")) if i.get("quantity") is not None else None,
                      "unit_price": V.parse_amount(i.get("unit_price")) if i.get("unit_price") is not None else None,
                      "amount": V.parse_amount(i.get("amount")) if i.get("amount") is not None else None})
    x["line_items"] = items
    x["tax_description"] = data.get("tax_description")
    x["tax_type"] = V.tax_type_from_text(data.get("tax_description"))
    x["currency"] = V.iso_currency(data.get("currency")) or "INR"
    x["document_type"] = "credit_note" if (data.get("document_type") == "credit_note"
                                           or (x.get("total_amount") or 0) < 0) else "invoice"
    x["vendor_name_printed"] = x.get("vendor_name")
    x["vendor_name_printed_conf"] = 0.85 if x.get("vendor_name") else 0.0
    x["is_scanned"] = bool(data.get("is_scanned"))
    x["is_invoice"] = data.get("is_invoice", True) is not False
    fc = data.get("field_confidence") or {}
    x["field_confidence"] = {f: (round(min(config.AI_CONFIDENCE_CAP, float(fc.get(f, 0.8) or 0)), 2)
                                 if x.get(f) not in (None, "") else 0.0) for f in FIELDS}
    x["field_source"] = {f: "AI" for f in FIELDS if x.get(f) not in (None, "")}
    x["field_evidence"] = {f: f"read by the AI (self-reported, capped at {config.AI_CONFIDENCE_CAP})"
                           for f in FIELDS if x.get(f) not in (None, "")}
    x["extraction_notes"] = data.get("extraction_notes")
    return x


def _response_text(resp):
    """The JSON text part of a generateContent response (skips any 'thought' parts)."""
    parts = resp["candidates"][0]["content"]["parts"]
    return next(p["text"] for p in parts if "text" in p and not p.get("thought"))


def gemini_extract(file_bytes, filename, api_key, model, timeout=None):
    """Returns (extraction_dict, meta). Raises ExtractionError on failure.
    timeout = total seconds allowed across attempts (None = generous default)."""
    if not api_key:
        raise ExtractionError("No GEMINI_API_KEY configured.")
    url = f"{API}/models/{model}:generateContent"
    parts = [{"inline_data": {"mime_type": mime_for(filename),
                              "data": base64.b64encode(file_bytes).decode()}},
             {"text": PROMPT}]
    # Reading an invoice needs little reasoning: ask for low thinking effort (much faster on
    # thinking models). Settings a model rejects are dropped one at a time on HTTP 400.
    gen = {"temperature": 0, "response_mime_type": "application/json", "response_schema": SCHEMA,
           "thinkingConfig": {"thinkingLevel": "low"}}
    optional = ["thinkingConfig", "response_schema"]
    t0 = time.time()
    deadline = t0 + (timeout or 120)
    last_err = None
    for attempt in range(4):
        left = deadline - time.time()
        if left < 3:
            last_err = (last_err or "") + f" Gave up after {int(time.time() - t0)} s."
            break
        try:
            resp = _post(url, api_key, {"contents": [{"parts": parts}], "generationConfig": gen},
                         timeout=max(3, left))
            data = normalise_ai(json.loads(_response_text(resp)))
            usage = resp.get("usageMetadata", {})
            return data, {"model": model, "engine": "gemini",
                          "latency_ms": int((time.time() - t0) * 1000),
                          "attempts": attempt + 1, "tokens": usage.get("totalTokenCount")}
        except urllib.error.HTTPError as e:
            detail = _http_detail(e)
            last_err = f"HTTP {e.code}: {detail}"
            if e.code == 404:
                last_err = f"Model '{model}' is not available to this key (HTTP 404: {detail})"
                break
            if e.code == 400 and optional:
                gen.pop(optional.pop(0), None)  # model doesn't support it: retry without
                continue
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(min(2 * (attempt + 1), max(0, deadline - time.time() - 3)))
                continue
            break
        except (KeyError, IndexError, StopIteration, json.JSONDecodeError) as e:
            last_err = f"Model returned an unreadable response ({type(e).__name__})."
        except Exception as e:                   # network, timeout
            last_err = f"{type(e).__name__}: {e}"
            if "timed out" in str(e).lower():
                last_err = f"AI didn't answer within {int(time.time() - t0)} s."
                break
            time.sleep(1)
    raise ExtractionError(last_err or "Unknown extraction failure.")


# --------------------------------------------------------------------------- hybrid
def ai_needed(local_x, local_err=None):
    """Why the AI should look at this document. Empty list = built-in result is good enough."""
    if local_err:
        return [f"built-in reader failed ({local_err})"]
    reasons = []
    if local_x.get("is_scanned"):
        reasons.append("it's a scan/photo, and OCR misreads are common")
    missing = [f for f in config.REQUIRED_FIELDS if local_x.get(f) in (None, "")]
    if missing:
        reasons.append("required field(s) not found: " + ", ".join(missing))
    conf = local_x.get("field_confidence") or {}
    low = [f"{f} ({conf.get(f, 0):.2f})" for f in config.CRITICAL_FIELDS
           if local_x.get(f) not in (None, "") and conf.get(f, 0) < config.CONFIDENCE_MIN]
    if low:
        reasons.append(f"confidence below {config.CONFIDENCE_MIN} on " + ", ".join(low))
    return reasons


def _same(f, a, b):
    if f in ("subtotal", "tax_amount", "total_amount"):
        return abs(float(a) - float(b)) <= config.MATH_SLACK_INR
    if f == "vendor_name":
        return V.norm_name(a) == V.norm_name(b)
    if f == "invoice_number":
        return V.invoice_key(a) == V.invoice_key(b)
    return V.norm_id(str(a)) == V.norm_id(str(b))


def _items_reconcile(x):
    items = [i.get("amount") for i in x.get("line_items") or [] if i.get("amount") is not None]
    if not items:
        return False
    target = x.get("subtotal")
    if target is None and x.get("total_amount") is not None:
        target = x["total_amount"] - (x.get("tax_amount") or 0)
    return target is not None and abs(sum(items) - target) <= config.MATH_SLACK_INR


def merge(local, ai):
    """Field-by-field merge of two readings.
    agree -> min(0.99, max(conf) + 0.05), source 'both'
    only one found it -> that value, its own confidence
    disagree on a CONFLICT_FIELD -> confidence 0.5, source 'conflict', ENGINE_CONFLICT (HOLD)
    disagree elsewhere -> higher-confidence value, confidence capped at 0.7, flagged."""
    lc, ac = local.get("field_confidence") or {}, ai.get("field_confidence") or {}
    le, ae = local.get("field_evidence") or {}, ai.get("field_evidence") or {}
    x, conf, src, ev, conflicts = {}, {}, {}, {}, []
    for f in FIELDS:
        lv, av = local.get(f), ai.get(f)
        l_has, a_has = lv not in (None, ""), av not in (None, "")
        if not l_has and not a_has:
            x[f], conf[f] = None, 0.0
            continue
        if not a_has:
            x[f], conf[f], src[f], ev[f] = lv, lc.get(f, 0.0), "local", le.get(f, "built-in reader")
        elif not l_has:
            x[f], conf[f], src[f], ev[f] = av, ac.get(f, 0.0), "AI", ae.get(f, "AI only")
        elif _same(f, lv, av):
            best = lv if lc.get(f, 0) >= ac.get(f, 0) else av
            x[f], conf[f], src[f] = best, round(min(0.99, max(lc.get(f, 0), ac.get(f, 0)) + 0.05), 2), "both"
            ev[f] = "built-in reader and AI agree"
        else:
            pick_local = lc.get(f, 0) >= ac.get(f, 0)
            x[f] = lv if pick_local else av
            critical = f in config.CONFLICT_FIELDS
            conf[f] = 0.5 if critical else round(min(0.7, max(lc.get(f, 0), ac.get(f, 0))), 2)
            src[f] = "conflict"
            ev[f] = f"engines disagree: built-in '{lv}' vs AI '{av}'"
            conflicts.append({"field": f, "local": lv, "ai": av, "critical": critical,
                              "kept": "local" if pick_local else "AI"})
    if _items_reconcile(local) or not ai.get("line_items"):
        x["line_items"] = local.get("line_items") or []
    elif _items_reconcile(ai) or not local.get("line_items"):
        x["line_items"] = ai.get("line_items") or []
    else:
        x["line_items"] = local.get("line_items") or []
    x["tax_type"] = local.get("tax_type") or ai.get("tax_type")
    x["tax_description"] = local.get("tax_description") or ai.get("tax_description")
    lcur, acur = local.get("currency") or "INR", ai.get("currency") or "INR"
    x["currency"] = lcur if lcur == acur else (lcur if lcur != "INR" else acur)   # disagree: keep the non-INR one
    if lcur != acur:
        conflicts.append({"field": "currency", "local": lcur, "ai": acur, "critical": False,
                          "kept": "local" if x["currency"] == lcur else "AI"})
    x["document_type"] = "credit_note" if "credit_note" in (local.get("document_type"), ai.get("document_type")) \
        else "invoice"
    x["vendor_name_printed"] = local.get("vendor_name_printed") or ai.get("vendor_name_printed")
    x["vendor_name_printed_conf"] = local.get("vendor_name_printed_conf") if local.get("vendor_name_printed") \
        else ai.get("vendor_name_printed_conf", 0.0)
    x["is_scanned"] = bool(local.get("is_scanned"))
    x["is_invoice"] = bool(local.get("is_invoice")) or bool(ai.get("is_invoice"))
    x["read_quality"] = local.get("read_quality")
    x["field_confidence"], x["field_source"], x["field_evidence"] = conf, src, ev
    x["conflicts"] = conflicts
    notes = [n for n in (local.get("extraction_notes"), ai.get("extraction_notes") and "AI: " + ai["extraction_notes"]) if n]
    x["extraction_notes"] = " ".join(notes)
    return x


def hybrid_extract(file_bytes, filename, local_fn=None, ai_fn=None, ai_label="Gemini"):
    """Built-in first, AI only when needed. ai_fn=None means no key (AI fallback off)."""
    local_fn = local_fn or local_extractor.extract
    t0 = time.time()
    try:
        lx, lm = local_fn(file_bytes, filename)
        lerr = None
    except Exception as e:
        lx, lm, lerr = None, {}, str(e)
    reasons = ai_needed(lx, lerr)
    meta = {"engine": "hybrid", "engines_run": ["built-in"], "ai_called": False, "local_meta": lm,
            "ai_reasons": reasons, "pages_read": lm.get("pages_read"), "page_count": lm.get("page_count"),
            "model": lm.get("model", "built-in reader")}

    def done(x):
        meta["latency_ms"] = int((time.time() - t0) * 1000)
        x.setdefault("conflicts", [])
        return x, meta

    if not reasons:
        meta["ai_reason"] = (f"AI not called: built-in reader found every required field with confidence "
                             f"≥ {config.CONFIDENCE_MIN} on a digital PDF.")
        return done(lx)
    why = "; ".join(reasons)
    if ai_fn is None:
        meta["ai_reason"] = f"AI would help ({why}) but AI fallback is off (no API key)."
        if lerr:
            raise ExtractionError(lerr)
        return done(lx)
    try:
        ax, am = ai_fn(file_bytes, filename)
    except Exception as e:
        meta["ai_error"] = str(e)
        meta["ai_reason"] = f"AI called because {why}, but it failed ({e}); using the built-in result."
        if lerr:
            raise ExtractionError(f"Built-in reader failed ({lerr}) and the AI fallback failed ({e}).")
        return done(lx)
    meta.update(ai_called=True, engines_run=["built-in", ai_label], ai_meta=am,
                ai_reason=f"AI called because {why}.",
                model=f"{lm.get('model', 'built-in reader')} + {am.get('model', ai_label)}")
    if lx is None:
        return done(ax)
    return done(merge(lx, ax))


# ---------------------------------------------------------------------------
# Offline backup: the known-correct extraction for the bundled sample invoices.
# Used for tests, and as a clearly-labelled fallback during a live demo.
FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tests", "fixtures")


def cached_extract(file_bytes, filename):
    path = os.path.join(FIXTURES, os.path.basename(filename).rsplit(".", 1)[0] + ".json")
    if not os.path.exists(path):
        raise ExtractionError("Offline backup only covers the bundled sample invoices.")
    with open(path) as f:
        x = json.load(f)
    x.setdefault("field_source", {k: "offline" for k in FIELDS if x.get(k) not in (None, "")})
    x.setdefault("conflicts", [])
    return x, {"model": "offline backup (recorded extraction)", "engine": "offline", "latency_ms": 0,
               "attempts": 1, "ai_called": False, "ai_reason": "Offline backup: no reader ran."}
