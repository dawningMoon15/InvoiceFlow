# InvoiceFlow: invoice PDF ➜ reasoned payment decision

AI Solutions Analyst case study, **PS-1 (Invoice processing)**.

Upload a vendor invoice (clean PDF, scanned PDF or phone photo). It runs through 10 visible stages
(receive → read → completeness & arithmetic → vendor & bank → GST compliance → duplicates → PO match →
amount vs remaining PO balance → net payable & due date → decision) and returns **APPROVE / HOLD / REJECT**, where every reason
carries a stable code (e.g. `BANK_MISMATCH`, `NEAR_DUPLICATE`). Holds go to a review queue that shows
the document side by side with what was read; a dashboard shows where the manual work comes from.

**Design principle: the reader reads, rules decide.** See `HOW_IT_WORKS.md` (also in the app),
`DECISIONS.md` for every design choice and its trade-off, and `AUDIT.md` for the requirements check.

## Files
| File | What |
|---|---|
| `app.py` | Streamlit UI: Process (live run), Review queue, Dashboard, Reference data, How it works |
| `charts.py` | Dashboard charts (Altair, bundled with Streamlit) and ₹ formatting |
| `pipeline.py` | The 10-stage process and all decision logic; every finding has a reason code |
| `local_extractor.py` | Built-in reader: pdfplumber word boxes / Tesseract TSV → label→value matching → fields + evidence-based confidence |
| `extractor.py` | Gemini reader (optional), Hybrid merge (local first, AI only when needed, cross-check), offline backup |
| `validators.py` | GSTIN checksum/PAN/state, IFSC, amounts, dates, OCR-safe invoice key |
| `config.py` | Business rules, label synonyms, reason-code glossary |
| `db.py` | SQLite: runs, PO ledger + per-invoice billing entries, stored documents |
| `data/` | Vendor master + PO register (stand-ins for the ERP) |
| `sample_invoices/` | 11 demo invoices (3 layouts, a scan, a photo) + `robustness/` files |
| `tools/make_invoices.py` | Generates samples, ground truth, offline fixtures and the holdout set |
| `tests/test_pipeline.py` | Full demo sequence, decision + reason codes (`--local` runs it through the real reader) |
| `tests/test_units.py` | Validators, hybrid engine with mocked readers, controls, robustness |
| `tests/eval_extraction.py` | Field-level accuracy per engine vs ground truth → `eval_results.json` |

## Run locally
```
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# OCR for scans/photos (optional; digital PDFs and offline mode don't need it)
brew install tesseract poppler            # Ubuntu: sudo apt install tesseract-ocr poppler-utils
streamlit run app.py
```
Optional AI fallback: `export GEMINI_API_KEY=...` (free key from Google AI Studio). Without a key the app
runs fully on the built-in reader and says "AI fallback: off (no key)".

## Test
```
python tests/test_pipeline.py            # offline fixtures: rules only
python tests/test_pipeline.py --local    # same sequence through the built-in reader (needs tesseract)
python tests/test_units.py
python tests/eval_extraction.py          # writes eval_results.json
python tests/calibration.py              # do confidence scores mean anything? -> calibration_results.json
pip install -r requirements-dev.txt && python tools/make_invoices.py   # regenerate samples
```

## Demo order (Reset demo data first; engine: Built-in or Hybrid)
| # | File | Expected | Why |
|---|---|---|---|
| 1 | 01_happy_acme | APPROVE | All checks pass; 0.5% over PO, inside tolerance |
| 2 | 02_split_part1_brightpath | APPROVE | First invoice against a split PO |
| 3 | 03_split_part2_brightpath | HOLD | `OVER_PO_BALANCE`: exceeds what's left on the PO |
| 4 | 05_scanned_zenith_no_po | HOLD | `PO_INFERRED` (+ `TAX_TYPE_MISMATCH`): scan, no PO printed |
| 5 | 04_duplicate_acme_resend | REJECT | `DUP_INVOICE_KEY`: same invoice as 01, new layout |
| 6 | 06_bank_change_zenith | HOLD | `BANK_MISMATCH`: "our bank account has changed" |
| 7 | Review queue → 05 | APPROVE | Confirm PO-2026-1003, note required |
| 8 | Review queue → 06 | APPROVE | Only with callback on a known number + a second, different approver |
| 9 | Dashboard | | Exceptions Pareto, PO burn, history → trace, **payment file** (net of TDS) |

Extra edge cases: 07 (missing invoice no. → HOLD), 08 (lines don't add up → HOLD), 09 (no decimals,
"Grand Total" → APPROVE), 10 after 09 (near-duplicate → HOLD), 11 (phone photo → APPROVE),
12 (credit note → HOLD `CREDIT_NOTE`, never paid), 13 (USD invoice → HOLD `CURRENCY_MISMATCH`),
14 (BrightPath's name on Acme's GSTIN and bank → HOLD `VENDOR_NAME_MISMATCH`), and
`robustness/` (not an invoice → REJECT; blank, password-protected, corrupt → HOLD; 2-page → APPROVE).

## Deploy (Streamlit Community Cloud, free)
1. Sign in at https://share.streamlit.io with the GitHub account that owns this repo.
2. **Create app → Deploy a public app from GitHub**: repository `dawningMoon15/InvoiceFlow`, branch `main`,
   main file `app.py`. Pick a short custom subdomain (e.g. `invoiceflow-ap`).
3. **Advanced settings**: Python **3.12** (tested). Secrets are optional:
   ```
   GEMINI_API_KEY = "your-free-ai-studio-key"
   # GEMINI_MODEL = "gemini-3.5-flash"   # optional; the app falls back if Google retires it
   ```
4. Deploy. First build takes a few minutes (`packages.txt` installs Tesseract + Poppler).
5. Smoke test: Dashboard → **Process the sample inbox** → 11 invoices, 4 approved · 6 on hold · 1 rejected.

Client data: scans go to Google Gemini when the AI fallback is on; on the free tier Google may use them to
improve its products. For real invoices use a paid key, *Built-in reader only*, or set the secret
`INVOICEFLOW_NO_AI = "1"`. Uploads on the shared demo app are visible to anyone with the link.

Notes: the app sleeps after a period without visitors and takes ~30 s to wake, so open it before a demo.
SQLite lives on the app's disk and resets on restart/redeploy; that's fine for a demo (Reset demo data
does the same). All visitors share one database.
