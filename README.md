# InvoiceFlow: invoice PDF ➜ reasoned payment decision

AI Solutions Analyst case study, **PS-1 (Invoice processing)**.

Upload a vendor invoice (clean PDF, scanned PDF or photo). It runs through 8 visible stages
(AI extraction → completeness & arithmetic → vendor verification → duplicate check →
PO match → amount vs remaining PO balance → decision) and returns **APPROVE / HOLD / REJECT**
with the reasons. A dashboard shows every past run, a review queue for holds, and live PO balances.

**Design principle: AI reads, rules decide.** See `HOW_IT_WORKS.md` (also the in-app "How it works" tab).

## Files
| File | What |
|---|---|
| `app.py` | Streamlit UI: live run view, dashboard, PO register |
| `pipeline.py` | The 8-stage process and all decision logic |
| `local_extractor.py` | Default free reader: PDF text layer + Tesseract OCR → JSON with confidence |
| `extractor.py` | Optional Gemini AI reader + offline backup |
| `packages.txt` | System packages for Streamlit Cloud (OCR) |
| `config.py` | Business rules: tolerance, confidence floor, required fields |
| `db.py` | SQLite run history + PO ledger |
| `data/` | Vendor master + PO register (stand-ins for the ERP) |
| `sample_invoices/` | 6 test invoices: happy path + edge cases |
| `tools/make_invoices.py` | Generates the sample invoices |
| `tests/test_pipeline.py` | Runs the full demo sequence and checks every decision (no API key needed) |

## Run locally
```
pip install -r requirements.txt
export GEMINI_API_KEY=your_key        # Windows: set GEMINI_API_KEY=your_key
streamlit run app.py
```

## Deploy (Streamlit Community Cloud)
New app → pick this repo → main file `app.py` → Advanced settings → Secrets:
```
GEMINI_API_KEY = "your_key"
# GEMINI_MODEL = "gemini-2.5-flash"   # optional override
```
