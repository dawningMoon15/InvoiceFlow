# Design decisions

Each entry: **Decision** · **Why** · **Rejected** · **Trade-off**.

### 1. Readers produce fields; rules decide
- **Decision:** Extraction only outputs fields + confidence + evidence; every APPROVE/HOLD/REJECT comes from deterministic rules in `config.py` / `pipeline.py`.
- **Why:** Same input → same decision, every decision explainable and auditable; AP controls must be reproducible.
- **Rejected:** Letting the LLM judge "should we pay this?".
- **Trade-off:** Rules must be written for each situation; a novel fraud pattern isn't caught until someone writes its rule.

### 2. Hybrid extraction: built-in first, AI only when needed
- **Decision:** Run the free layout-aware reader; call Gemini only if the document is a scan/photo, a required field is missing, or a critical field's confidence < 0.75.
- **Why:** Most digital invoices are read perfectly in ~10 ms for free; the AI is spent where it adds value (messy minority).
- **Rejected:** AI for every invoice (slow, rate-limited, can hallucinate silently); built-in only (brittle on unusual scans).
- **Trade-off:** A confidently-wrong built-in read on a clean PDF never gets a second opinion; mitigated by arithmetic, checksum and master-data checks downstream.

### 3. Field-by-field merge with conflict = HOLD
- **Decision:** Agree → confidence max+0.05 (source "both"); one found it → that one; disagree on invoice no./total/PO/bank a/c/GSTIN → confidence 0.5 + `ENGINE_CONFLICT` HOLD; other fields → higher-confidence value, capped at 0.7.
- **Why:** Two independent readers agreeing is strong evidence; disagreement on money or identity is exactly where silent errors cost money.
- **Rejected:** "Trust the AI" or "trust whoever is more confident".
- **Trade-off:** More holds on genuinely ambiguous scans; that's the intended cost.

### 4. AI self-reported confidence capped at 0.90
- **Decision:** Gemini's per-field confidence is capped at `AI_CONFIDENCE_CAP`.
- **Why:** LLM self-confidence isn't calibrated; one engine alone should never look as sure as two that agree.
- **Rejected:** Using the model's number as-is.
- **Trade-off:** An AI-only field can never be "very high" confidence even when it's right.

### 5. Layout-aware label→value reading instead of line regexes
- **Decision:** Word boxes (pdfplumber / Tesseract TSV) → find label synonyms (config) → nearest value right or below with the right type pattern.
- **Why:** Invoices are spatial key–value documents; the old line regexes only worked on the layouts they were written for.
- **Rejected:** More regexes; a trained layout model (LayoutLM etc. — heavy, not free to host).
- **Trade-off:** Synonym lists need maintenance; unusual labels ("Consideration payable") are missed until added.

### 6. Confidence from evidence, not constants
- **Decision:** 0.55 for a correctly-shaped value, +0.40 label on the same line (+0.32 below), ×mean OCR word confidence for scans, −0.30 if the GSTIN checksum fails, +0.04 when subtotal+tax=total.
- **Why:** The `CONFIDENCE_MIN` gate is meaningless if every digital value scores 0.97.
- **Rejected:** Fixed per-source constants (old 0.97 / 0.80).
- **Trade-off:** Weights are hand-set, not learned; they'd need calibrating on real invoices.

### 7. Vendor identity from GSTIN → master, not "first line"
- **Decision:** Valid GSTIN → name from the vendor master (also via the PAN inside the GSTIN); else fuzzy match of the header block; else largest header text (unknown vendor).
- **Why:** A GSTIN is a unique, checksummed ID; the first text line is often "TAX INVOICE" or a logo caption.
- **Rejected:** First line of text.
- **Trade-off:** The reader depends on master data; an unknown vendor's name is a best guess (but unknown vendors are rejected anyway).

### 8. OCR repair only when a checksum or fixed format confirms it
- **Decision:** GSTIN/IFSC characters in the wrong class are swapped (O↔0, I↔1…) by position; for ambiguous positions the GSTIN checksum must pick exactly one candidate.
- **Why:** Recovers real OCR errors (seen on samples 05 and 11) without inventing data.
- **Rejected:** Free-form "closest valid" correction.
- **Trade-off:** Only fixes single-class swaps; anything else becomes `GSTIN_INVALID` HOLD.

### 9. Duplicate key folds OCR confusions (O→0, I/L→1, S→5, B→8)
- **Decision:** `invoice_key()` normalises both the new and stored invoice numbers the same way.
- **Why:** A scanned re-send reading "INV-A-778I" must still match "INV-A-7781".
- **Rejected:** Exact string match (misses OCR'd duplicates); fuzzy edit distance (flags genuinely sequential numbers like …0451/…0457).
- **Trade-off:** Two real invoices differing only by S vs 5 would collide → false REJECT; judged rare and visible in the trace.

### 10. Near-duplicate = same vendor + same total (±₹1) within 45 days, different number → HOLD
- **Decision:** `NEAR_DUPLICATE` HOLD, using invoice dates.
- **Why:** Re-billing the same supply under a new number defeats exact-key checks.
- **Rejected:** REJECT (recurring retainers legitimately repeat the amount); no check.
- **Trade-off:** Monthly fixed-fee vendors will hold every month within the window; a per-vendor allow-list is the next step.

### 11. GST controls: checksum, PAN vs master, tax type
- **Decision:** `GSTIN_INVALID`, `GSTIN_MISMATCH` (same PAN, other state), `PAN_MISMATCH` (other entity), `TAX_TYPE_MISMATCH` (IGST across states, CGST+SGST within) — all HOLD.
- **Why:** Wrong tax type or GSTIN means the buyer can lose input tax credit; these are standard Indian AP checks.
- **Rejected:** Only checking the GST rate.
- **Trade-off:** Assumes place of supply = vendor's state vs ours; services with a different place-of-supply rule would need an override.

### 12. Fixed the sample data instead of weakening the rules
- **Decision:** Corrected all vendor/buyer GSTIN check digits and made BrightPath (Karnataka→Karnataka) charge CGST+SGST; regenerated 01–06 with the same names and outcomes. 04/05 keep their (incorrect) CGST+SGST on purpose.
- **Why:** The original sample GSTINs all failed the official checksum and 02/03 charged IGST intra-state, so real controls would have held the "happy path".
- **Rejected:** Downgrading GSTIN/tax-type checks to warnings.
- **Trade-off:** The PDFs' bytes changed (old versions kept outside the repo); the demo script is unchanged.

### 13. Line-level arithmetic, then lines→subtotal→+tax→total
- **Decision:** Each check with ₹1 slack (line rounding: max(₹1, 1 paisa × qty)); any failure → `MATH_MISMATCH` HOLD.
- **Why:** Padding and typo'd subtotals are common and cheap to catch.
- **Rejected:** Total-only check.
- **Trade-off:** Discounts/round-off lines not modelled yet would cause holds.

### 14. Date anomalies are warnings, not holds
- **Decision:** Future date, > 180 days old, due before issue → `DATE_ANOMALY` WARN.
- **Why:** Usually typos; blocking payment for them creates noise.
- **Rejected:** HOLD.
- **Trade-off:** A deliberately back-dated invoice is only flagged, not stopped (other controls still apply).

### 15. Every stage is wrapped; an exception becomes a HOLD and the run is saved
- **Decision:** `STAGE_ERROR` HOLD per stage; intake problems (empty, >10 MB, wrong type) REJECT with a message; unreadable/blank/encrypted → `EXTRACTION_FAILED` HOLD; non-invoice → `NOT_AN_INVOICE` REJECT.
- **Why:** A live demo or a production queue must never crash or silently drop a document.
- **Rejected:** Letting exceptions propagate.
- **Trade-off:** A code bug shows up as a hold, not a crash; it's visible in the trace and the Pareto, so it won't hide.

### 16. Reason codes on every finding
- **Decision:** Stable codes (`config.REASON_CODES`) plus the human message.
- **Why:** The manager's question is "which rule/vendor creates the work?" — only countable codes answer it.
- **Rejected:** Free-text reasons only.
- **Trade-off:** New checks must register a code (enforced by an assert).

### 17. Two-user UI with page navigation in session state
- **Decision:** Sidebar pages (Process · Review queue · Dashboard · Reference data · How it works); buttons move between them ("Go to review" opens the run).
- **Why:** The clerk lives in the queue, the manager in the dashboard; tabs can't be switched programmatically.
- **Rejected:** Tabs; separate multipage app files.
- **Trade-off:** Widget state resets when a page isn't shown (handled for the reviewer name).

### 18. Review shows the document beside the fields; note mandatory; before/after stored
- **Decision:** Original file stored in SQLite; page images via pdftoppm (pdfplumber fallback); PO picker limited to this vendor's open POs; `decision` (system) and `final_decision` (human) both kept with reviewer, time, note, PO.
- **Why:** Reviewers verify against the source, auditors need who/when/why.
- **Rejected:** JSON-only review.
- **Trade-off:** Database grows with documents (≤10 MB each).

### 19. Measure extraction against ground truth, with a holdout set
- **Decision:** Generator writes ground truth for every sample; `eval_extraction.py` scores each field per engine; three holdout invoices in layouts never used for tuning are reported separately.
- **Why:** "X% of fields" is a defensible claim; tuning on the test set is not.
- **Rejected:** Eyeballing a few files.
- **Trade-off:** Still synthetic invoices; real vendor PDFs would score lower. First holdout run scored 97.2% (one bug: a date-like piece inside an invoice number); after the fix, 100%. The holdout is therefore no longer strictly unseen.

### 21. Dashboard built for the AP manager's questions, with Altair for the charts
- **Decision:** Stat tiles with context lines, decision mix (rules vs after review), exceptions ranked by count and by ₹, open holds, vendor table, PO burn meters, filterable history → trace; every chart has a table view. Charts use Altair via `st.altair_chart` (ships with Streamlit, no new dependency).
- **Why:** A manager needs "where does the manual work come from, how much money is waiting, which POs are about to run out", not just counts. `st.bar_chart` truncated labels and couldn't show status colours or labels.
- **Rejected:** Plotly or other new charting libraries; staying on `st.bar_chart`.
- **Trade-off:** Slightly more chart code (`charts.py`); one blue for single-series bars, status colours only where colour means good/hold/stop, always with a text label.

### 22. "Process the sample inbox" button
- **Decision:** One click runs the 11 bundled invoices in demo order with the selected reader.
- **Why:** A reviewer opening the deployed link cold should see a populated dashboard in seconds, and it shows batch processing, not only one-at-a-time.
- **Rejected:** Pre-seeding the database (it would look fake and reset on Cloud restarts anyway).
- **Trade-off:** Running it twice correctly produces duplicate rejects; the help text says so.

### 23. Verify the AI model with a real one-token call, and fall back automatically
- **Decision:** On start-up (cached 1 h) the app probes the configured Gemini model with a tiny request; if Google won't serve it, it tries `gemini-flash-latest`, then the newest Flash model the key lists, and says which one it uses. If none answer, AI fallback switches off with a clear message.
- **Why:** Found on the live deployment: `gemini-2.5-flash` appeared in ListModels but returned HTTP 404 on every call, so the "model available" check lied and the AI never helped (the hybrid fell back to the built-in reader, as designed).
- **Rejected:** Trusting ListModels; hard-coding a newer model name that will also be retired one day.
- **Also:** Requests ask for low "thinking" effort (reading an invoice needs little reasoning; the first live runs took 33–59 s with default thinking), and in Hybrid mode the AI gets at most `AI_TIMEOUT_S` = 30 s before the built-in reading is used, so a slow AI call can't stall a live demo.
- **Trade-off:** Up to six tiny API calls per hour on the free tier; the model used may differ from `GEMINI_MODEL` (shown in the sidebar); a scan that the AI can't finish in 30 s is decided on the built-in reading alone (the trace says so).

### 24. Confidence is an evidence score, validated as a ranking - not sold as a probability
- **Decision:** Keep the hand-set evidence weights, describe the number as an evidence score, and validate it with `tests/calibration.py` (56 deliberately degraded scans/photos, 339 readings).
- **Why (measured):** Scores rank correctly (below 0.50 → 18% right, 0.50–0.75 → 75%, 0.75–0.90 → 97%, 0.90–0.95 → 99%, 0.95+ → 39/39). Above the 0.75 gate, 4 of 217 readings were wrong (1.8%); none led to a payment: 30 documents had a wrong vendor/GSTIN/invoice no./PO/bank/total and 0 were approved - arithmetic, checksum and master-data checks stopped them. Only 10 readings scored 0.99, so "99% sure" is **not** proven (95% range 72–100%); the clean-sample eval (0 errors in 195) only bounds the error rate below ~1.5%.
- **Rejected:** Claiming 0.99 = 99%; fitting a calibration curve on 339 synthetic readings (would overfit).
- **Trade-off:** The number is honest but not a probability; real calibration needs a few hundred real invoices with corrections from the review queue. The hybrid "both agree → 0.99" score is untested until `python tests/calibration.py --engine hybrid` is run with a key.

### 25. A misread is not a fact: poor scans HOLD instead of REJECT
- **Decision:** `VENDOR_UNKNOWN` and `NOT_AN_INVOICE` REJECT only when the read is trustworthy (valid GSTIN, confidently read name, or exact digital-PDF text; OCR quality ≥ `READ_QUALITY_MIN`). Otherwise they HOLD.
- **Why (found by the stress test):** 20 badly degraded invoices from *known* vendors were being rejected as "unknown vendor" or "not an invoice" - telling a real supplier "we won't pay" because our OCR failed. After the fix: 0 rejects, 50 holds, 6 approvals (all correct).
- **Rejected:** Rejecting on any unmatched name.
- **Trade-off:** A genuinely unknown vendor sending a terrible scan now costs a human look instead of an automatic reject.

### 26. Credit notes and zero bills are never payable
- **Decision:** `document_type` (built-in: "credit note/memo" or a negative total; AI: schema field) → HOLD `CREDIT_NOTE` / `AMOUNT_INVALID`; PO matching and amount checks skip them; `db.add_billing` refuses amounts ≤ 0 and `db.review` refuses to approve them.
- **Why (found by a probe):** a credit note was APPROVED "for payment" and drove PO billing negative, silently creating budget headroom.
- **Rejected:** treating credits as negative invoices against the PO.
- **Trade-off:** credit offsets are left to AP (not automated).

### 27. Non-INR invoices hold
- **Decision:** currency read from markers on the total line (else the page); anything but INR → HOLD `CURRENCY_MISMATCH`, no PO amount comparison. Readers disagreeing on currency keep the non-INR value.
- **Why (found by a probe):** a $1,420 invoice was approved as ₹1,420.
- **Rejected:** auto-converting at a daily rate (the contract rate is what matters, and it's not in our data).
- **Trade-off:** every foreign invoice needs a person.

### 28. The printed name must agree with the GSTIN's owner
- **Decision:** the reader keeps `vendor_name_printed` separately from the master-resolved name; after a GSTIN match, a printed name that matches *another* vendor → HOLD `VENDOR_NAME_MISMATCH`; a merely different trade name → WARN.
- **Why (found by a probe):** "BrightPath" on Acme's GSTIN and bank passed silently: a classic impersonation pattern.
- **Rejected:** HOLD on any name difference (legal vs trade names would flood the queue).
- **Trade-off:** an unrelated wrong name only warns; the GSTIN + bank checks still protect payment.

### 29. All times in IST
- **Decision:** `validators.now_local()` (zoneinfo, fixed +05:30 fallback) everywhere a timestamp or "today" is taken.
- **Why:** Streamlit Cloud runs in UTC; the live dashboard showed 02:00 at 07:30 IST.
- **Trade-off:** a single-timezone app; multi-entity clients would need per-entity zones.

### 30. Bank-change approvals need a callback and a second person
- **Decision:** approving a `BANK_MISMATCH` hold requires: confirmed callback on a number already on file, who confirmed it, which account to pay, and a second approver whose name differs from the reviewer's. Enforced in `db.review` (the UI only mirrors it); stored on the run and in the payment file.
- **Why:** the CFO's first question; one person typing "ok" was enough before.
- **Rejected:** blocking approval entirely (the user chose to keep a controlled path); real logins (out of scope for the demo).
- **Trade-off:** without authentication the second name is an attestation, not proof of identity.

### 31. TDS and net payable
- **Decision:** vendor master carries `tds_section`/`tds_rate`; TDS on the taxable value excluding GST (CBDT circular 23/2017), shown as PASS `TDS_APPLIED` with net payable. PO billing stays gross.
- **Why:** paying the gross invoice overpays the vendor and leaves the buyer liable for the TDS.
- **Rejected:** reading TDS from the invoice (vendors rarely print it correctly).
- **Trade-off:** thresholds (194C ₹30k/₹1L), lower-deduction certificates and 194Q are out of scope.

### 32. Payment file, protected reset, MSME pay-by, ROI tile, data notices
- **Decision:** CSV of approved invoices (net payable, account, approvers, MSME pay-by); Reset behind a confirmation; MSME vendors get a 45-day pay-by date (WARN ≤ 7 days); dashboard shows estimated clerk time saved (12 min/invoice, an explicit assumption); notices that free-tier Gemini may use data and that demo uploads are shared, plus `INVOICEFLOW_NO_AI`.
- **Why:** answers "then what?", protects a live demo, and addresses the client's legal and privacy questions.
- **Trade-off:** the payment file is a mock format, not a specific bank's.

### 33. Navigation that survives a changing badge
- **Decision:** the current page lives in `ss["page"]`; the sidebar radio is keyed by the hold count and re-initialises from it.
- **Why (found in browser testing):** approving an invoice changed the "· N waiting" label, Streamlit treated the radio as new, and the reviewer was thrown back to the Process page.
- **Trade-off:** slightly more navigation code.

### 34. The app reloads its own modules when the code changes
- **Decision:** on every run, `app.py` compares the modification times of its modules with those it loaded; if any changed, it reloads them in dependency order, re-runs the DB migration and clears cached results.
- **Why (found on the live deployment):** after a push, Streamlit Cloud re-ran the new `app.py` against the *old* `pipeline`/`db`/`extractor` still in memory: the new screens ran on the old rules, and a credit note was approved for payment.
- **Rejected:** relying on a manual "Reboot app" after every push (easy to forget before a demo).
- **Trade-off:** a few `stat` calls per run; module-level state is rebuilt on change.

### 20. Free stack only
- **Decision:** pdfplumber + Tesseract + Poppler (packages.txt), optional free Gemini key, SQLite, Streamlit Community Cloud.
- **Why:** Brief constraint; also zero marginal cost per invoice when the AI isn't needed.
- **Rejected:** Paid OCR/IDP APIs, hosted DB.
- **Trade-off:** Cloud SQLite resets on restart; Tesseract is weaker than commercial OCR on bad photos.
