# 5-minute demo video: script

Before recording: open the deployed app (wakes it up), click **Reset demo data**, choose **Built-in reader**
(or **Hybrid** if a Gemini key is set), keep **Pace stages for viewing** on. Close other tabs.

| Time | Screen | Say (roughly) |
|---|---|---|
| 0:00–0:30 | Process page | "AP teams open every invoice, find the PO, check the numbers and decide. InvoiceFlow does that end to end and explains every decision. One principle: the software only *reads*; written rules *decide*, so the same invoice always gets the same answer." |
| 0:30–1:20 | Run **01_happy_acme** | Walk the stages as they appear: read (engine, why AI was/wasn't called, field confidences), arithmetic, vendor & bank, GST check digit and tax type, duplicates, PO match, amount vs balance. "0.5% over the PO, inside our 2% / ₹5,000 tolerance, so it's approved and noted." |
| 1:20–2:00 | Run **02** then **03** | "Vendors split POs. 02 is approved and the PO ledger updates; 03 asks for more than what's left, so it's held as over-billing, not compared to the original PO amount." |
| 2:00–2:40 | Run **05** (scan, no PO) | "A scanned image with no PO printed. OCR reads it, the PO is inferred from vendor + amount, but inferred means a person confirms. It also charges CGST+SGST from a Delhi vendor, which would lose us the tax credit." Click **Go to review**. |
| 2:40–3:20 | Review queue → 05 | Document on the left, what was read on the right, problem fields marked. Confirm PO-2026-1003, write a note, approve. "System decision and human decision are both kept, with who and why." |
| 3:20–4:00 | Run **04** then **06** | 04: "Same invoice number as 01, re-sent as a 'payment reminder' in a different layout. A file-hash check would miss it; vendor + invoice number catches it: rejected." 06: "'Our bank account has changed': the most common invoice fraud. Held until someone calls the vendor on a known number." |
| (optional +20 s) | Review queue → 06 | "Approving a bank change needs a callback on a number we already have and a second person: the button stays disabled until both are recorded." |
| 4:00–4:45 | Dashboard | "For the AP manager: straight-through rate, value approved vs stopped, and which rules create the manual work, by count and by rupees. Open holds and their age, vendors, and which POs are about to run out. Click any run to see its full trace. And the output: a payment file, net of TDS, with the account and who approved." |
| 4:45–5:00 | (any) | "Readers are measured against ground truth, including invoice layouts I never tuned on. Next steps: read straight from the AP inbox, goods-receipt matching, ERP write-back." |

If something goes wrong live: switch the engine to **Offline backup** (replays the known-correct reading of
the samples) and carry on; the rules and UI are identical.
