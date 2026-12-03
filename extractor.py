"""AI extraction: send the invoice (PDF or image) to Gemini, get structured JSON back.

The AI's ONLY job is reading. It never decides anything - rules in pipeline.py do.
It is told to return null instead of guessing and to rate its own confidence.
"""
import base64
import json
import os
import time
import urllib.error
import urllib.request

PROMPT = """You are an accounts-payable data extraction engine. Read this vendor invoice
(it may be a clean PDF or a poor-quality scan) and extract the fields below.

Rules:
- Copy values exactly as printed. Do NOT invent or infer values that are not on the document.
- If a field is not present or unreadable, return null for it.
- Amounts: plain numbers, no currency symbols or commas (e.g. 118590.00).
- po_number: only if a purchase order / order reference is explicitly printed. Otherwise null.
- If line items are bundled into one line, return that single line.
- tax_amount: total of all tax lines (e.g. CGST + SGST). If tax is not shown separately, null.
- vendor_bank_account: the account number the vendor asks to be paid into.
- field_confidence: your confidence 0.0-1.0 that each value is correct (use 0 for null fields).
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
        "is_scanned": {"type": "BOOLEAN"},
        "field_confidence": {"type": "OBJECT", "properties": {
            k: {"type": "NUMBER"} for k in
            ["vendor_name", "invoice_number", "invoice_date", "po_number", "total_amount"]}},
        "extraction_notes": _str,
    },
    "required": ["vendor_name", "invoice_number", "total_amount", "line_items",
                 "field_confidence", "is_scanned"],
}


class ExtractionError(Exception):
    pass


def mime_for(filename):
    ext = filename.lower().rsplit(".", 1)[-1]
    return {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg",
            "jpeg": "image/jpeg", "webp": "image/webp"}.get(ext, "application/pdf")


def _post(url, key, body, timeout=90):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "x-goog-api-key": key})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def gemini_extract(file_bytes, filename, api_key, model):
    """Returns (extraction_dict, meta). Raises ExtractionError on failure."""
    if not api_key:
        raise ExtractionError("No GEMINI_API_KEY configured.")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    parts = [{"inline_data": {"mime_type": mime_for(filename),
                              "data": base64.b64encode(file_bytes).decode()}},
             {"text": PROMPT}]
    gen = {"temperature": 0, "response_mime_type": "application/json",
           "response_schema": SCHEMA}
    t0 = time.time()
    last_err = None
    for attempt in range(3):
        try:
            resp = _post(url, api_key, {"contents": [{"parts": parts}], "generationConfig": gen})
            text = resp["candidates"][0]["content"]["parts"][0]["text"]
            data = json.loads(text)
            usage = resp.get("usageMetadata", {})
            return data, {"model": model, "latency_ms": int((time.time() - t0) * 1000),
                          "attempts": attempt + 1,
                          "tokens": usage.get("totalTokenCount")}
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="ignore")[:300]
            last_err = f"HTTP {e.code}: {detail}"
            if e.code == 400 and "response_schema" in gen:
                gen.pop("response_schema")       # older/other models: fall back to prompt-only JSON
                continue
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(2 * (attempt + 1))    # rate limit / transient: back off and retry
                continue
            break
        except (KeyError, IndexError, json.JSONDecodeError) as e:
            last_err = f"Model returned an unreadable response ({e})."
        except Exception as e:                   # network, timeout
            last_err = str(e)
            time.sleep(1)
    raise ExtractionError(last_err or "Unknown extraction failure.")


# ---------------------------------------------------------------------------
# Offline backup: pre-recorded extractions for the 6 sample invoices only.
# Used for tests, and as a clearly-labelled fallback if the AI API is down
# during a live demo. Real uploads always go to the model.
FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tests", "fixtures")


def cached_extract(file_bytes, filename):
    path = os.path.join(FIXTURES, os.path.basename(filename).rsplit(".", 1)[0] + ".json")
    if not os.path.exists(path):
        raise ExtractionError("Offline mode only works for the bundled sample invoices.")
    with open(path) as f:
        return json.load(f), {"model": "offline-cache", "latency_ms": 0, "attempts": 1}
