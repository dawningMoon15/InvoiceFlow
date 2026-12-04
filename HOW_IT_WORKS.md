## How InvoiceFlow works

**The problem.** An AP clerk opens every vendor invoice, finds the purchase order, checks the numbers and decides whether to pay. It's slow, and the expensive mistakes (paying twice, paying a fraudster's bank account, losing GST credit) happen on tired Friday afternoons.

**What this does.** You drop in an invoice (a PDF, a scan or a phone photo). Ten visible checks run, and you get **APPROVE**, **HOLD** (a person decides) or **REJECT** (don't pay), with the exact reasons.

> **The reader reads. Rules decide.** Software only turns the document into fields, each with a confidence score. Every decision is a written-down business rule, so the same invoice always gets the same answer and you can see why. When reading is uncertain, a person checks it. Nothing is guessed.

### Why hybrid extraction
- A **built-in reader** (free, instant, no data leaves the server) finds labels such as "Invoice No", "Grand Total" or "A/c" and reads the value beside or below each one. It handles most clean PDFs on its own.
- An **AI reader** is called only when it's worth it: for scans and photos, when a required field is missing, or when confidence is low. Most invoices never reach it, which keeps cost and delay down.
- When both readers run, they **cross-check each other**. If they disagree on an amount, an invoice number, a PO, a GSTIN or a bank account, the invoice is held for a person. An AI misreading is caught instead of quietly paid.

### Controls we apply
| Control | Catches | Outcome |
|---|---|---|
| Vendor is in the approved master and not blocked | Unknown or blocked suppliers | Reject |
| Bank account / IFSC match what we have on file | The classic "our bank details changed" fraud | Hold |
| GSTIN check digit, and it belongs to this vendor | Misreads and made-up GST numbers | Hold |
| Right tax type (IGST between states, CGST+SGST within one) | Invoices that would lose input tax credit | Hold |
| Same invoice number seen before (OCR slips like O/0 ignored) | Double payment, re-sent "reminders" | Reject |
| Same vendor and amount within 45 days, new number | The same bill sent twice under a new number | Hold |
| Lines × rate, lines → subtotal, + tax → total | Arithmetic errors and padding | Hold |
| PO exists, is open, is this vendor's, has balance left (2% / ₹5,000 tolerance) | Over-billing, split-PO abuse, wrong PO | Hold |
| Dates (future, over 180 days old, due before issued) | Stale or odd invoices | Warning |
| Credit notes and zero-value documents | Paying out on a credit, or quietly freeing PO budget | Hold (never approvable) |
| Currency other than INR | A $1,420 bill treated as ₹1,420 | Hold |
| Printed name vs the GSTIN's owner | An invoice headed with one supplier's name but another's GSTIN/bank | Hold |
| Bank change approval needs a callback on a known number and a second person | One tired clerk approving a fraudster's account | Enforced at review |
| TDS by vendor section, and MSME 45-day pay-by date | Overpaying (TDS) and late-payment penalties (MSME) | Shown; MSME warns ≤ 7 days |

**HOLD means a person decides.** Holds wait in the **Review queue**, oldest first, with the invoice image beside what was read and the problem fields marked. The reviewer picks the PO, writes a note, and approves or rejects. The system's decision and the human's decision are both kept. Approved invoices download as a **payment file**: net of TDS, the account to pay, who approved it. The **Dashboard** shows which rules and vendors create the manual work, how much money is held or stopped, and how full each PO is.

**Assumptions.** INR and Indian GST; one invoice per file. CSV files stand in for the ERP's vendor and PO data. In production, invoices would arrive from the AP inbox rather than by upload. Times are IST. When the AI fallback is on, scans go to Google Gemini; use a paid key or the built-in reader for real client data.
