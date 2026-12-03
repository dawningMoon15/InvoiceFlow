"""Generate realistic sample invoice PDFs for the demo.

Run:  python tools/make_invoices.py
Creates PDFs in sample_invoices/. Two different visual layouts (vendors format
invoices differently) plus one scanned, image-only invoice with no PO reference.
"""
import os
import random
import subprocess
import tempfile

from PIL import Image, ImageFilter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

OUT = os.path.join(os.path.dirname(__file__), "..", "sample_invoices")
BUYER = ["Northwind Retail Pvt Ltd", "4th Floor, Prestige Tower, MG Road",
         "Bengaluru, Karnataka 560001", "GSTIN: 29AAACN7788Q1Z9"]


def inr(x):
    """Indian digit grouping: 1234567.5 -> 12,34,567.50"""
    neg = x < 0
    s = f"{abs(x):.2f}"
    whole, dec = s.split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    return ("-" if neg else "") + whole + "." + dec


def layout_classic(path, v):
    """Layout A: header band, itemised table, tax separated."""
    c = canvas.Canvas(path, pagesize=A4)
    W, H = A4
    c.setFillColor(colors.HexColor("#1f3a5f"))
    c.rect(0, H - 35 * mm, W, 35 * mm, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(18 * mm, H - 17 * mm, v["vendor"])
    c.setFont("Helvetica", 9)
    c.drawString(18 * mm, H - 24 * mm, v["vendor_addr"])
    c.drawString(18 * mm, H - 29 * mm, f"GSTIN: {v['gstin']}")
    c.setFont("Helvetica-Bold", 22)
    c.drawRightString(W - 18 * mm, H - 20 * mm, "TAX INVOICE")

    c.setFillColor(colors.black)
    y = H - 48 * mm
    c.setFont("Helvetica-Bold", 10)
    c.drawString(18 * mm, y, "Bill To:")
    c.setFont("Helvetica", 9)
    for i, line in enumerate(BUYER):
        c.drawString(18 * mm, y - (5 + 4.5 * i) * mm, line)

    meta = [("Invoice No:", v["inv_no"]), ("Invoice Date:", v["date"]),
            ("Due Date:", v["due"])]
    if v.get("po"):
        meta.append(("PO Reference:", v["po"]))
    for i, (k, val) in enumerate(meta):
        c.setFont("Helvetica-Bold", 9)
        c.drawString(120 * mm, y - 4.5 * i * mm, k)
        c.setFont("Helvetica", 9)
        c.drawString(148 * mm, y - 4.5 * i * mm, val)

    y = H - 85 * mm
    c.setFillColor(colors.HexColor("#e8eef5"))
    c.rect(15 * mm, y - 2 * mm, W - 30 * mm, 8 * mm, fill=1, stroke=0)
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 9)
    cols = [18, 110, 135, 165]
    for x, h in zip(cols, ["Description", "Qty", "Rate (INR)", "Amount (INR)"]):
        c.drawString(x * mm, y, h)
    c.setFont("Helvetica", 9)
    sub = 0
    for desc, qty, rate in v["lines"]:
        y -= 8 * mm
        amt = qty * rate
        sub += amt
        c.drawString(cols[0] * mm, y, desc)
        c.drawString(cols[1] * mm, y, str(qty))
        c.drawString(cols[2] * mm, y, inr(rate))
        c.drawRightString((W - 18 * mm), y, inr(amt))
    tax = round(sub * 0.18, 2)
    y -= 12 * mm
    c.line(120 * mm, y + 6 * mm, W - 15 * mm, y + 6 * mm)
    for label, val, bold in [("Subtotal", sub, False), (v.get("tax_label", "IGST @ 18%"), tax, False),
                             ("TOTAL (INR)", sub + tax, True)]:
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 10 if bold else 9)
        c.drawString(120 * mm, y, label)
        c.drawRightString(W - 18 * mm, y, inr(val))
        y -= 6 * mm

    y -= 10 * mm
    c.setFont("Helvetica-Bold", 9)
    c.drawString(18 * mm, y, "Bank details for payment")
    c.setFont("Helvetica", 9)
    if v.get("bank_note"):
        c.setFillColor(colors.HexColor("#b00020"))
        c.drawString(18 * mm, y - 5 * mm, v["bank_note"])
        c.setFillColor(colors.black)
        y -= 5 * mm
    c.drawString(18 * mm, y - 5 * mm, f"A/c No: {v['bank']}   IFSC: {v['ifsc']}")
    c.setFont("Helvetica-Oblique", 8)
    c.drawString(18 * mm, 20 * mm, "This is a computer generated invoice. Payment terms: Net 30.")
    c.save()


def layout_minimal(path, v):
    """Layout B: plain letter-style, bundled single line, tax shown as one figure."""
    c = canvas.Canvas(path, pagesize=A4)
    W, H = A4
    c.setFont("Times-Bold", 16)
    c.drawCentredString(W / 2, H - 25 * mm, v["vendor"].upper())
    c.setFont("Times-Roman", 10)
    c.drawCentredString(W / 2, H - 31 * mm, v["vendor_addr"] + "  |  GST " + v["gstin"])
    c.line(20 * mm, H - 35 * mm, W - 20 * mm, H - 35 * mm)
    c.setFont("Times-Bold", 12)
    c.drawString(20 * mm, H - 48 * mm, v.get("title", "INVOICE"))
    c.setFont("Times-Roman", 10)
    y = H - 58 * mm
    lines = [f"Ref: {v['inv_no']}", f"Dated {v['date']}",
             "To: " + BUYER[0] + ", " + BUYER[2]]
    if v.get("po"):
        lines.append(f"Against your order {v['po']}")
    for l in lines:
        c.drawString(20 * mm, y, l)
        y -= 6 * mm
    y -= 6 * mm
    if v.get("body"):
        c.drawString(20 * mm, y, v["body"])
        y -= 10 * mm
    sub = sum(q * r for _, q, r in v["lines"])
    tax = round(sub * 0.18, 2)
    desc = v.get("bundle_desc") or "; ".join(d for d, _, _ in v["lines"])
    c.drawString(20 * mm, y, desc)
    c.drawRightString(W - 20 * mm, y, "Rs. " + inr(sub))
    y -= 7 * mm
    c.drawString(20 * mm, y, "GST (CGST 9% + SGST 9%)")
    c.drawRightString(W - 20 * mm, y, "Rs. " + inr(tax))
    y -= 9 * mm
    c.setFont("Times-Bold", 11)
    c.drawString(20 * mm, y, "Amount payable")
    c.drawRightString(W - 20 * mm, y, "Rs. " + inr(sub + tax))
    c.setFont("Times-Roman", 10)
    y -= 16 * mm
    c.drawString(20 * mm, y, f"Remit to A/c {v['bank']}, IFSC {v['ifsc']}")
    c.drawString(20 * mm, 25 * mm, "Authorised signatory")
    c.save()


def make_scanned(src_pdf, dst_pdf, seed=7):
    """Turn a clean PDF into an image-only 'scan': low dpi, grey, tilted, noisy."""
    random.seed(seed)
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["pdftoppm", "-r", "110", "-png", "-singlefile", src_pdf,
                        os.path.join(td, "p")], check=True)
        img = Image.open(os.path.join(td, "p.png")).convert("L")
        img = img.rotate(1.4, expand=True, fillcolor=235)
        px = img.load()
        w, h = img.size
        for _ in range(w * h // 60):
            x, y = random.randrange(w), random.randrange(h)
            px[x, y] = random.randint(150, 220)
        img = img.filter(ImageFilter.GaussianBlur(0.6))
        img.point(lambda p: min(255, p + 12)).save(dst_pdf, "PDF", resolution=110)


ACME = dict(vendor="Acme Office Supplies Pvt Ltd", gstin="27AABCA1234F1Z5",
            vendor_addr="Plot 14, MIDC Andheri East, Mumbai 400093",
            bank="50100234564521", ifsc="HDFC0001234")
BRIGHT = dict(vendor="BrightPath Logistics LLP", gstin="29AAKFB5678K1Z2",
              vendor_addr="Survey 88, Hoskote Industrial Area, Bengaluru 562114",
              bank="91802003347765", ifsc="UTIB0000456")
ZENITH = dict(vendor="Zenith IT Services Pvt Ltd", gstin="07AACCZ9012M1Z8",
              vendor_addr="B-42, Okhla Phase II, New Delhi 110020",
              bank="00112233445566", ifsc="ICIC0000789")


def main():
    os.makedirs(OUT, exist_ok=True)
    p = lambda n: os.path.join(OUT, n)

    # 1. Happy path: explicit PO, total 0.5% over PO (inside tolerance)
    layout_classic(p("01_happy_acme.pdf"), dict(ACME, inv_no="INV-A-7781", date="03-Nov-2026",
        due="03-Dec-2026", po="PO-2026-1001", lines=[
            ("HP 88A toner cartridge", 20, 2450), ("A4 copier paper (ream, 75gsm)", 150, 230),
            ("Desk stationery kit", 34, 500)]))

    # 2 + 3. Split PO: two invoices against one PO; the second over-bills
    layout_classic(p("02_split_part1_brightpath.pdf"), dict(BRIGHT, inv_no="BP/26/0451",
        date="16-Nov-2026", due="16-Dec-2026", po="PO-2026-1002", tax_label="IGST @ 18%",
        lines=[("FTL freight, Hoskote DC to stores (1-15 Nov)", 24, 12500)]))
    layout_classic(p("03_split_part2_brightpath.pdf"), dict(BRIGHT, inv_no="BP/26/0467",
        date="28-Nov-2026", due="28-Dec-2026", po="PO-2026-1002",
        lines=[("FTL freight, Hoskote DC to stores (16-30 Nov)", 20, 12500)]))

    # 4. Duplicate: same invoice no. re-sent with a different layout, bundled lines
    layout_minimal(p("04_duplicate_acme_resend.pdf"), dict(ACME, inv_no="INV-A-7781",
        date="03-Nov-2026", po="PO-2026-1001", title="PAYMENT REMINDER - INVOICE COPY",
        body="Kindly arrange payment for the invoice below at the earliest.",
        bundle_desc="Office supplies as per order (toner, paper, stationery kits)",
        lines=[("x", 1, 100500)]))

    # 5. Scanned image, no PO reference anywhere
    with tempfile.TemporaryDirectory() as td:
        clean = os.path.join(td, "z.pdf")
        layout_minimal(clean, dict(ZENITH, inv_no="ZIT-2611", date="21-Nov-2026",
            bundle_desc="Laptop provisioning & imaging - 40 units", lines=[("x", 40, 5000)]))
        make_scanned(clean, p("05_scanned_zenith_no_po.pdf"))

    # 6. Bank account on invoice differs from vendor master (fraud signal)
    layout_classic(p("06_bank_change_zenith.pdf"), dict(ZENITH, inv_no="ZIT-2618",
        date="25-Nov-2026", due="25-Dec-2026", po="PO-2026-1004",
        bank="77889900112233", ifsc="YESB0000321",
        bank_note="Please note: our bank account has changed. Use the details below.",
        lines=[("Helpdesk support retainer - Dec 2026", 1, 50000)]))
    print("Wrote:", sorted(os.listdir(OUT)))


if __name__ == "__main__":
    main()
