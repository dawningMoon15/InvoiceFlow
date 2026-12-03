## How InvoiceFlow works

**Problem:** An AP clerk opens each vendor invoice PDF, finds the matching PO in a spreadsheet, checks the numbers and decides. It's slow and repetitive, and a tired person on a Friday afternoon makes expensive mistakes (double payments, paying a fraudster's bank account).

**What this does:** It takes an invoice (a clean PDF, a scan, or a photo), runs it through 8 visible stages, and returns **APPROVE / HOLD / REJECT** with the exact reasons.

### The one design principle
> **AI reads. Rules decide.**
> The extraction engine only turns a messy document into structured fields (built-in PDF-text + OCR reader by default, free and no API key; a Gemini AI vision model can be switched on for messier layouts). Every decision after that is a plain, written-down rule. The same invoice always gets the same decision, and each decision explains itself. If the AI isn't sure, the invoice goes to a human; the process never guesses.

### The 8 stages
| # | Stage | What it does | Can cause |
|---|---|---|---|
| 1 | Receive | Stores the file and its fingerprint (SHA-256) | - |
| 2 | Read | Digital PDF: read the text layer. Scan/photo: OCR (Tesseract). Pull out the fields + a confidence score for each (lower for OCR, 0 if missing). Never guesses | HOLD if unreadable |
| 3 | Completeness & arithmetic | Required fields present? Line items = subtotal? Subtotal + tax = total? Valid GST rate? Is the AI confident? | HOLD |
| 4 | Vendor | Match by GSTIN (fallback: name similarity). Vendor approved? Bank account same as on file? | REJECT (unknown or blocked vendor), HOLD (bank/GSTIN mismatch) |
| 5 | Duplicate | Same vendor + invoice number seen before, or the exact same file? | REJECT |
| 6 | PO match | Cited PO exists, is open, belongs to this vendor. No PO printed → suggest one from vendor + amount | HOLD |
| 7 | Amount | Compares the invoice to the PO's **remaining** balance (not the original amount), so split invoicing works | HOLD if over tolerance |
| 8 | Decision | Any reject → REJECT, else any hold → HOLD, else APPROVE | - |

### Rules (all in `config.py`)
- **Tolerance:** an invoice may exceed the PO balance by up to 2%, capped at ₹5,000. Covers rounding and small freight or price drift; anything larger needs a person.
- **AI confidence floor:** 0.75 on vendor name, invoice number and total.
- **Required fields:** vendor name, invoice number, total.
- Approved invoices are added to the PO's billed amount, so the next invoice against the same PO sees the true remaining balance.
- **HOLD means a human decides.** Holds wait in the Dashboard review queue; the reviewer approves or rejects with a note, which is stored in the record of the run.

### Edge cases built in
1. **Split PO with over-billing** (02 → 03): PO for ₹5.9L. Invoice 1 for ₹3.54L is approved. Invoice 2 for ₹2.95L is more than the ₹2.36L left → HOLD.
2. **Duplicate in disguise** (04): the same invoice number sent again as a "payment reminder" with a different layout and the line items bundled together. A file-fingerprint check alone would miss it; vendor + invoice number catches it → REJECT.
3. **Scanned invoice, no PO** (05): an image-only PDF with no text layer. OCR reads it; the PO is inferred from vendor + amount, but because it's inferred → HOLD with a suggested PO.
4. **Bank account changed** (06): the invoice says "our bank account has changed." This is the most common invoice-fraud pattern → HOLD; verify by phone on a known number.
Also handled: an exact re-upload (duplicate), AI service outage (HOLD instead of a crash), unknown or blocked vendors, closed POs, a PO that belongs to another vendor.

### Assumptions
- Currency is INR and the buyer is in India (GST). Vendor master and PO register are CSVs standing in for the ERP.
- One invoice per file.
- Invoices arrive by upload. In production this would be an email inbox watcher.

### What I'd build next
Read invoices straight from the AP inbox · goods-receipt (3-way) matching · tolerances per vendor · learning from reviewer decisions · ERP write-back · Slack/email alerts for holds.
