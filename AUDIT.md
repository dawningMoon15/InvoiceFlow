# InvoiceFlow — Audit against the brief (PS-1)

Brief: *ASA Case Study — Candidate Guide.pdf* (the repo has no `CASE_STUDY.pdf`; this is the brief that was supplied).
Audit taken **before** any change in this round. The "After" column is filled in at the end (see bottom).

Legend: **PASS** meets the requirement · **PARTIAL** works but has a gap a grader could find · **FAIL** missing.

## 1. Requirements from the brief

| # | Requirement (brief wording, condensed) | Before | Evidence (file:function) | Gap |
|---|---|---|---|---|
| R1 | Process actually executes end-to-end on a real input, not a mockup | PASS | `pipeline.py:run`, `app.py` tab_run loop | — |
| R2 | Accepts real inputs: clean PDFs | PASS | `local_extractor.py:_text` (pdftotext) | — |
| R3 | Accepts scanned images | PARTIAL | `local_extractor.py:_text` (pdftoppm→tesseract, first 2 pages) | On 05 the OCR path misses GSTIN and bank a/c; no EXIF/rotation handling for photos; confidence is a constant 0.80 |
| R4 | "Different vendors format them differently" | PARTIAL | `local_extractor.py:parse` | Line-regex parser tuned to the two sample layouts: `MONEY` needs `.dd` decimals, vendor = first text line, labels hard-coded. Unseen layouts (labels in a left column, "Grand Total 1,18,590", "Bill No") will fail silently |
| R5 | Line items itemised **or** bundled | PASS | `parse` line-item branch; sample 04 is bundled | Line-level qty × rate not checked |
| R6 | Tax embedded **or** separated | PARTIAL | `pipeline.py:run.validate` (warn "tax not shown separately"; GST-slab check) | No check that the *type* of tax (IGST vs CGST+SGST) is right for the vendor's state — a real ITC loss |
| R7 | PO reference explicit **or** implied | PASS | `pipeline.py:run.po_match` (inference from vendor + open balance) | — |
| R8 | Critical info missing (no invoice #, no date, no total) | PARTIAL | `validate`: `REQUIRED_FIELDS` → HOLD, date → warn | Logic exists but no sample invoice exercises it, so it's unproven in the demo |
| R9 | Approved-vendor rule | PASS | `run.vendor` (reject unknown / blocked) | Unknown vs blocked share wording, no stable code |
| R10 | PO amounts & tolerance thresholds | PASS | `run.amount`, `config.TOLERANCE_*` | — |
| R11 | Duplicate-detection rules | PARTIAL | `run.duplicate`, `db.find_prior` (vendor + normalised invoice no., or file hash) | No near-duplicate (same vendor + amount, new number); OCR confusions (O/0, I/1) defeat the key |
| R12 | Vendor splits one PO into several invoices | PASS | `db.add_billing` ledger + `run.amount` uses remaining balance | — |
| R13 | Amounts close but not exact | PASS | `pipeline.tolerance` (2%, cap ₹5,000) | — |
| R14 | Clear, reasoned decision that it can explain | PARTIAL | `Stage.add` messages; `run` decision roll-up | Messages are good prose, but there is no stable **reason code**, so nothing can be counted or charted |
| R15 | Everything in between visible | PASS | stage generator + `app.py:render_stage` | Read stage doesn't say which engine ran or why |
| R16 | 2–4 non-trivial edge cases, designed by the candidate | PASS | samples 02/03 split-over-bill, 04 disguised duplicate, 05 scan without PO, 06 bank change | — |
| R17 | Intuitive UI with a **live run view** | PASS | `app.py` tab_run (`st.empty` per stage, pacing toggle) | — |
| R18 | **Dashboard**: history, status and outputs across runs | PARTIAL | `app.py` tab_dash (6 KPIs, filterable table, run detail) | No exception breakdown, value-at-risk, vendor or PO view, hold ageing; review queue is mixed into the history page |
| R19 | Human stays in control of uncertain cases (implied by "decision… explain it") | PARTIAL | `db.review`, dashboard "Resolve this hold" | Reviewer can't see the document next to the fields; no reviewer identity; original vs final not clearly stored; can approve against a PO of another vendor |
| R20 | Live and runnable (deployable link) | PARTIAL | `requirements.txt`, `packages.txt`, `README.md` Deploy | Not verified in this audit; SQLite on Streamlit Cloud is ephemeral |
| R21 | Explainable to a non-technical buyer | PASS | `HOW_IT_WORKS.md` (in-app tab) | Slightly long; no "why hybrid" or "controls we apply" summary |
| R22 | Handles edge cases gracefully, doesn't break live | PARTIAL | `run.extract` try/except → HOLD | Only the extract stage is guarded. An exception in any other stage crashes the app and the run is **not saved**. No file-size limit; corrupt/encrypted PDFs untested |

**Score before: 10 PASS · 12 PARTIAL · 0 FAIL.**

## 2. Honest critique

### Extraction robustness on unseen layouts
- **It's fitted to the samples.** Against the six bundled files the built-in reader is almost perfect (only the OCR'd 05 loses GSTIN and bank account). That's because each regex was written while looking at these two layouts. It reads *lines of text*, not *labels next to values*.
- **Specific failure modes:** amounts without decimals are invisible (`MONEY` needs `.dd`); vendor name = the first line of text (breaks on any invoice that starts with "TAX INVOICE" or a logo caption); the invoice-number regex matches "Ref" anywhere; dates are not normalised (`03-Nov-2026` stays a string, so date maths is impossible); any money-bearing line that isn't total/subtotal/tax becomes a line item.
- **Confidence is a constant** (0.97 digital, 0.80 OCR), not evidence. The `CONFIDENCE_MIN` gate can therefore never fire on a digital PDF, however wrong the value.
- **Gemini is all-or-nothing.** Either every invoice goes to the LLM (slow, rate-limited, can hallucinate quietly) or none does. There is no cross-check between the two readers.

### UI navigation flows
- Four tabs, but the two real users (AP clerk, AP manager) have no home of their own. The **review queue lives at the bottom of the history page** behind a select box: a clerk has to find a run id to act on a HOLD.
- After a run ends in HOLD there's no "go to review" path; the user must switch tab and re-find it.
- The reviewer sees extracted JSON but **not the invoice image**, so they can't verify a field without opening the PDF elsewhere.
- Sidebar engine choice says nothing about *why* the AI was or wasn't used.

### Dashboard usefulness to an AP manager
- KPIs answer "how many", not "**why** and **how much**". The manager's real questions — *which rule or vendor is generating the manual work, how much money is sitting in holds, how old are the holds, which POs are nearly exhausted* — have no answer on screen.
- "Value stopped" exists; "value approved", "AI fallback rate", "average processing time" and hold ageing don't.

### Data-model gaps
- `runs` has no reason-code column, no engine/AI-called flag, no `invoice_date` (needed for near-duplicate windows and ageing), no reviewer identity, and the original vs final decision only implicitly (`decision` vs `final_decision`).
- The original document isn't stored, so the review screen can't show it.
- PO billing is a single running number (`po_ledger.billed_to_date`) with no per-invoice entries: an approval can't be traced back or reversed.
- `db.review` accepts any PO, including one belonging to a different vendor or already closed.
- Vendor master and PO register are CSVs (fine as an ERP stand-in, but say so).
- Sample data issue found during the audit: **every GSTIN in `vendors.csv` (and the buyer's) fails the official mod-36 check digit**, and BrightPath (Karnataka, state 29) bills a Karnataka buyer with **IGST**, which is wrong under GST law (intra-state = CGST + SGST). Any real GSTIN/tax-type control would flag the "happy path" samples.

## 3. After this round

| # | Requirement | Before | After | Evidence after |
|---|---|---|---|---|
| R1 | Runs end-to-end on real input | PASS | PASS | `pipeline.py:run`; browser-driven demo sequence verified |
| R2 | Clean PDFs | PASS | PASS | `local_extractor.py:_pdf_words` (pdfplumber word boxes) |
| R3 | Scanned images / photos | PARTIAL | PASS | `local_extractor.py:_preprocess` (EXIF, lighting, deskew), `_ocr` (Tesseract TSV), `validators.gstin_repair/ifsc_repair`; 05 and 11 read 12/12 |
| R4 | Different vendor formats | PARTIAL | PASS* | `local_extractor.py:_label_hits/_pick_labelled`, `config.FIELD_LABELS`; 3 layouts + 2 holdout layouts, `tests/eval_extraction.py` |
| R5 | Itemised or bundled lines | PASS | PASS | `local_extractor.py:_line_items` (column-aware, multi-page); line-level maths in `pipeline.run.validate` |
| R6 | Tax embedded or separated | PARTIAL | PASS | `pipeline.run.gst` (`TAX_TYPE_MISMATCH`), `validate` (`TAX_NOT_SEPARATE`, `GST_RATE_UNUSUAL`) |
| R7 | PO explicit or implied | PASS | PASS | `pipeline.run.po_match` (`PO_INFERRED`, `PO_AMBIGUOUS`) |
| R8 | Missing critical info | PARTIAL | PASS | `validate` `MISSING_FIELD`; sample 07 (no invoice number) |
| R9 | Approved vendors | PASS | PASS | `run.vendor` (`VENDOR_UNKNOWN`, `VENDOR_BLOCKED`; PAN fallback) |
| R10 | PO amounts & tolerance | PASS | PASS | `run.amount`, `config.TOLERANCE_*` |
| R11 | Duplicate detection | PARTIAL | PASS | `validators.invoice_key` (OCR folding), `db.find_near_duplicates` (`NEAR_DUPLICATE`); sample 10 |
| R12 | Split PO | PASS | PASS | `db.add_billing` + `po_billings` entries |
| R13 | Close but not exact | PASS | PASS | `pipeline.tolerance` |
| R14 | Reasoned, explainable decision | PARTIAL | PASS | Stable codes on every finding (`config.REASON_CODES`, asserted in `Stage.add`) + message |
| R15 | Everything in between visible | PASS | PASS | Read stage shows engine(s), why AI was/wasn't called, per-field value/confidence/source/evidence (`app.py:engine_panel/field_table`) |
| R16 | 2–4 non-trivial edge cases | PASS | PASS | 02/03, 04, 05, 06 + 07–11 + robustness files |
| R17 | Live run view | PASS | PASS | `app.py:page_process` |
| R18 | Dashboard | PARTIAL | PASS | `app.py:page_dashboard`: 8 KPIs, exceptions Pareto (count + ₹), vendor table, hold ageing, PO utilisation, filtered history → trace |
| R19 | Human in control of uncertain cases | PARTIAL | PASS | `app.py:page_review` (document side by side, flagged fields, PO picker, mandatory note), `db.review` (guards, reviewer, before/after) |
| R20 | Live and runnable | PARTIAL | PARTIAL | Runs locally (verified); not deployed in this round; SQLite resets on Streamlit Cloud restarts |
| R21 | Explainable to a buyer | PASS | PASS | `HOW_IT_WORKS.md` ("Why hybrid", "Controls we apply"), `DECISIONS.md` |
| R22 | Graceful on bad inputs | PARTIAL | PASS | `pipeline.run.stage` (`STAGE_ERROR`), intake limits, `tests/test_units.py:Robustness` |

**Score after: 21 PASS · 1 PARTIAL · 0 FAIL.** R20 becomes PASS once the Streamlit Cloud app is live
(code verified on a clean Python 3.12 install from `requirements.txt`; deploy steps in README).

## 4. Submission checklist (what the brief asks you to send)

| Deliverable / expectation | Status | Notes |
|---|---|---|
| Link to the process, live and runnable | Ready to deploy | Needs the one-time Streamlit Cloud setup (README → Deploy) |
| 5-minute demo video (happy path + at least one edge case, narrated) | To record | Script with timings in `DEMO_SCRIPT.md` |
| Live run view showing each stage | Done | Process page |
| Dashboard: history, status, outputs across runs | Done | Dashboard page (KPIs, decisions, exceptions Pareto, holds, vendors, PO burn, history → trace) |
| 2–4 non-trivial edge cases | Done | Lead with 4 (split-PO over-billing, disguised duplicate, scan without PO, bank change); the rest are "also handled" |
| Assumptions written down for the interview | Done | `HOW_IT_WORKS.md` (Assumptions), `DECISIONS.md` |
| Rehearsed demo inputs and order | Done | README "Demo order", `DEMO_SCRIPT.md` |
| No Zamp/Pace tooling | Done | Python, Streamlit, pdfplumber, Tesseract, optional Gemini |
\* R4 is measured on synthetic invoices only (100% on 12 samples and on 3 holdout invoices after one bug fix; first holdout run 97.2%). Real vendor PDFs will score lower; see `DECISIONS.md` #19.


## 5. Red-team round (grill review) - what changed

Probes found and fixed: credit note approved for payment (now HOLD, never billed), USD approved as INR (now HOLD),
name/GSTIN impersonation passed (now HOLD), TDS ignored (net payable computed), UTC timestamps (IST), bank-change
approvable by one person typing a note (callback + second approver enforced), no output after APPROVE (payment
file), one-click public reset (confirmation). Stress test after the changes: 68 degraded documents, **0 wrong
payment fields approved**, 0 genuine invoices rejected.

Still open, by design, for "what I'd build next": goods-receipt (3-way) matching, GSTR-2B / IRN checks, logins and
approval limits, AP-inbox ingestion, ERP write-back, TDS thresholds.
