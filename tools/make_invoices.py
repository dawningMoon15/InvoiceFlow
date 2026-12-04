"""Generate the sample invoices, their ground truth, and the offline fixtures.

Run:  python tools/make_invoices.py          (needs reportlab + Pillow + numpy, and pdftoppm)

Writes
  sample_invoices/*.pdf|jpg              the demo invoices (01-11)
  sample_invoices/robustness/*.pdf       files that must not crash the process
  tests/ground_truth/<name>.json         what is actually printed on each invoice
  tests/fixtures/<name>.json             offline-backup extraction (= ground truth + confidences)

Three visual layouts, because vendors format invoices differently:
  classic  - header band, itemised table, tax lines separate        (Acme, BrightPath, Zenith, Sunrise)
  minimal  - letter style, bundled single line, tax as one figure    (resend/reminder, scanned)
  columns  - two-column: labels on the left, values beside them      (Coastal Print Works)
"""
import json
import os
import random
import subprocess
import tempfile

import numpy as np
from PIL import Image, ImageFilter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.pdfencrypt import StandardEncryption
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
OUT = os.path.join(ROOT, "sample_invoices")
ROBUST = os.path.join(OUT, "robustness")
GT_DIR = os.path.join(ROOT, "tests", "ground_truth")
FIX_DIR = os.path.join(ROOT, "tests", "fixtures")
BUYER = ["Northwind Retail Pvt Ltd", "4th Floor, Prestige Tower, MG Road",
         "Bengaluru, Karnataka 560001", "GSTIN: 29AAACN7788Q1ZB"]
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def iso(d):
    """'03-Nov-2026' -> '2026-11-03'"""
    if not d:
        return None
    dd, mon, yy = d.split("-")
    return f"{yy}-{MONTHS.index(mon) + 1:02d}-{int(dd):02d}"


def inr(x, decimals=True):
    """Indian digit grouping: 1234567.5 -> 12,34,567.50 (or 12,34,568 without decimals)"""
    neg = x < 0
    s = f"{abs(x):.2f}" if decimals else f"{abs(round(x)):d}"
    whole, dec = (s.split(".") + [""])[:2]
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    return ("-" if neg else "") + whole + ("." + dec if decimals else "")


def tax_lines(v, sub):
    """[(label, amount)] for the vendor's tax mode (18% GST)."""
    if v.get("tax_mode", "IGST") == "IGST":
        return [(v.get("tax_label", "IGST @ 18%"), round(sub * 0.18, 2))]
    half = round(sub * 0.09, 2)
    return [("CGST @ 9%", half), ("SGST @ 9%", half)]


def truth(v, sub_printed, taxes, total, items, scanned=False):
    return {
        "vendor_name": v["vendor"], "vendor_gstin": v["gstin"], "vendor_bank_account": v["bank"],
        "vendor_ifsc": v["ifsc"], "invoice_number": v.get("inv_no"), "invoice_date": iso(v.get("date")),
        "due_date": iso(v.get("due")), "po_number": v.get("po"),
        "line_items": [{"description": d, "quantity": q, "unit_price": r, "amount": round(q * r, 2)}
                       for d, q, r in items],
        "subtotal": sub_printed, "tax_amount": round(sum(a for _, a in taxes), 2),
        "tax_description": " + ".join(l for l, _ in taxes),
        "tax_type": "IGST" if "IGST" in taxes[0][0] else "CGST+SGST",
        "total_amount": total, "is_scanned": scanned, "is_invoice": True,
        "currency": v.get("currency", "INR"), "document_type": v.get("document_type", "invoice"),
    }


# --------------------------------------------------------------------------- layout A
def layout_classic(path, v):
    """Header band, itemised table (can run over pages), tax separated."""
    dec = v.get("decimals", True)
    cur = v.get("currency", "INR")
    c = canvas.Canvas(path, pagesize=A4)
    W, H = A4

    def header(cont=False):
        c.setFillColor(colors.HexColor("#1f3a5f"))
        c.rect(0, H - 35 * mm, W, 35 * mm, fill=1, stroke=0)
        c.setFillColor(colors.white)
        c.setFont("Helvetica-Bold", 18)
        c.drawString(18 * mm, H - 17 * mm, v["vendor"])
        c.setFont("Helvetica", 9)
        c.drawString(18 * mm, H - 24 * mm, v["vendor_addr"])
        c.drawString(18 * mm, H - 29 * mm, f"GSTIN: {v['gstin']}")
        c.setFont("Helvetica-Bold", 22)
        c.drawRightString(W - 18 * mm, H - 20 * mm, v.get("title", "TAX INVOICE"))
        c.setFillColor(colors.black)
        if cont:
            c.setFont("Helvetica-Oblique", 9)
            c.drawString(18 * mm, H - 45 * mm, f"(continued from page {cont})")

    def table_head(y):
        c.setFillColor(colors.HexColor("#e8eef5"))
        c.rect(15 * mm, y - 2 * mm, W - 30 * mm, 8 * mm, fill=1, stroke=0)
        c.setFillColor(colors.black)
        c.setFont("Helvetica-Bold", 9)
        for x, h in zip(cols, ["Description", "Qty", f"Rate ({cur})", f"Amount ({cur})"]):
            c.drawString(x * mm, y, h)
        c.setFont("Helvetica", 9)

    header()
    y = H - 48 * mm
    c.setFont("Helvetica-Bold", 10)
    c.drawString(18 * mm, y, "Bill To:")
    c.setFont("Helvetica", 9)
    for i, line in enumerate(BUYER):
        c.drawString(18 * mm, y - (5 + 4.5 * i) * mm, line)
    meta = []
    if v.get("inv_no"):
        meta.append((v.get("number_label", "Invoice No:"), v["inv_no"]))
    meta += [("Invoice Date:", v["date"]), ("Due Date:", v["due"])]
    if v.get("po"):
        meta.append(("PO Reference:", v["po"]))
    for i, (k, val) in enumerate(meta):
        c.setFont("Helvetica-Bold", 9)
        c.drawString(120 * mm, y - 4.5 * i * mm, k)
        c.setFont("Helvetica", 9)
        c.drawString(148 * mm, y - 4.5 * i * mm, val)

    cols = [18, 110, 135, 165]
    y = H - 85 * mm
    table_head(y)
    sub, page, per_page = 0, 1, v.get("rows_per_page", 99)
    for n, (desc, qty, rate) in enumerate(v["lines"]):
        if n and n % per_page == 0:
            c.setFont("Helvetica-Oblique", 8)
            c.drawString(18 * mm, 20 * mm, f"Page {page} - continued overleaf")
            c.showPage()
            page += 1
            header(cont=page - 1)
            y = H - 55 * mm
            table_head(y)
        y -= 8 * mm
        amt = qty * rate
        sub += amt
        c.drawString(cols[0] * mm, y, desc)
        c.drawString(cols[1] * mm, y, str(qty))
        c.drawString(cols[2] * mm, y, inr(rate, dec))
        c.drawRightString((W - 18 * mm), y, inr(amt, dec))
    printed_sub = v.get("printed_subtotal", sub)
    taxes = tax_lines(v, printed_sub)
    total = round(printed_sub + sum(a for _, a in taxes), 2)
    y -= 12 * mm
    c.line(120 * mm, y + 6 * mm, W - 15 * mm, y + 6 * mm)
    rows = [("Subtotal", printed_sub, False)] + [(l, a, False) for l, a in taxes] + \
           [(v.get("total_label", f"TOTAL ({cur})"), total, True)]
    for label, val, bold in rows:
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 10 if bold else 9)
        c.drawString(120 * mm, y, label)
        c.drawRightString(W - 18 * mm, y, inr(val, dec))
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
    return truth(v, printed_sub, taxes, total, v["lines"])


# --------------------------------------------------------------------------- layout B
def layout_minimal(path, v):
    """Plain letter-style, bundled single line, tax shown as one figure."""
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
    lines = [f"Ref: {v['inv_no']}", f"Dated {v['date']}", "To: " + BUYER[0] + ", " + BUYER[2]]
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
    gt = truth(v, None, [("GST (CGST 9% + SGST 9%)", tax)], round(sub + tax, 2), [])
    gt["line_items"] = [{"description": desc, "quantity": None, "unit_price": None, "amount": sub}]
    gt["tax_type"] = "CGST+SGST"
    return gt


# --------------------------------------------------------------------------- layout C
def layout_columns(path, v):
    """Two-column: label column on the left with values beside it, buyer block on
    the right, 'Particulars / HSN / Qty / Unit Price / Line Total' table."""
    c = canvas.Canvas(path, pagesize=A4)
    W, H = A4
    c.setFillColor(colors.HexColor("#0f766e"))
    c.rect(0, H - 8 * mm, W, 8 * mm, fill=1, stroke=0)
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 15)
    c.drawString(18 * mm, H - 22 * mm, v["vendor"])
    c.setFont("Helvetica", 8.5)
    c.drawString(18 * mm, H - 28 * mm, v["vendor_addr"])
    c.setFont("Helvetica-Bold", 20)
    c.setFillColor(colors.HexColor("#0f766e"))
    c.drawRightString(W - 18 * mm, H - 22 * mm, "INVOICE")
    c.setFillColor(colors.black)

    y = H - 42 * mm
    rows = []
    if v.get("inv_no"):
        rows.append(("Bill No.", v["inv_no"]))
    rows += [("Bill Date", v["date"]), ("Order Ref", v.get("po") or "-"), ("Supplier GSTIN", v["gstin"])]
    for i, (k, val) in enumerate(rows):
        c.setFont("Helvetica-Bold", 9)
        c.drawString(18 * mm, y - 6 * i * mm, k)
        c.setFont("Helvetica", 9)
        c.drawString(52 * mm, y - 6 * i * mm, val)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(118 * mm, y, "Billed to")
    c.setFont("Helvetica", 9)
    for i, line in enumerate(BUYER):
        c.drawString(118 * mm, y - 5 * (i + 1) * mm, line)

    y = H - 82 * mm
    c.setStrokeColor(colors.HexColor("#0f766e"))
    c.line(15 * mm, y + 5 * mm, W - 15 * mm, y + 5 * mm)
    c.line(15 * mm, y - 2.5 * mm, W - 15 * mm, y - 2.5 * mm)
    c.setFont("Helvetica-Bold", 9)
    heads = [("Sl", 18, "l"), ("Particulars", 27, "l"), ("HSN/SAC", 108, "l"), ("Qty", 135, "r"),
             ("Unit Price", 160, "r"), ("Line Total", 192, "r")]
    for h, x, al in heads:
        (c.drawString if al == "l" else c.drawRightString)(x * mm, y, h)
    c.setFont("Helvetica", 9)
    sub = 0
    for n, (desc, qty, rate) in enumerate(v["lines"], 1):
        y -= 7 * mm
        amt = qty * rate
        sub += amt
        c.drawString(18 * mm, y, str(n))
        c.drawString(27 * mm, y, desc)
        c.drawString(108 * mm, y, v.get("hsn", "4911"))
        c.drawRightString(135 * mm, y, f"{qty:,}")
        c.drawRightString(160 * mm, y, inr(rate))
        c.drawRightString(192 * mm, y, inr(amt))
    printed_sub = v.get("printed_subtotal", sub)
    taxes = tax_lines(v, printed_sub)
    total = round(printed_sub + sum(a for _, a in taxes), 2)
    y -= 14 * mm
    for label, val, bold in [("Taxable Value", printed_sub, False)] + [(l, a, False) for l, a in taxes] + \
                            [(v.get("total_label", "Net Amount Payable"), total, True)]:
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 10 if bold else 9)
        c.drawString(118 * mm, y, label)
        c.drawRightString(192 * mm, y, "₹ " + inr(val) if False else inr(val))
        y -= 6 * mm
    y -= 8 * mm
    for i, (k, val) in enumerate([("Payable to A/c No.", v["bank"]), ("IFSC Code", v["ifsc"]),
                                  ("Bank", v.get("bank_name", "Indian Overseas Bank"))]):
        c.setFont("Helvetica-Bold", 9)
        c.drawString(18 * mm, y - 6 * i * mm, k)
        c.setFont("Helvetica", 9)
        c.drawString(52 * mm, y - 6 * i * mm, val)
    c.setFont("Helvetica-Oblique", 8)
    c.drawString(18 * mm, 18 * mm, "Payment within 30 days. Subject to Chennai jurisdiction.")
    c.save()
    return truth(v, printed_sub, taxes, total, v["lines"])


# --------------------------------------------------------------------------- image effects
def _render(pdf, dpi):
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["pdftoppm", "-r", str(dpi), "-png", "-singlefile", pdf, os.path.join(td, "p")], check=True)
        return Image.open(os.path.join(td, "p.png")).copy()


def make_scanned(src_pdf, dst_pdf, seed=7):
    """Turn a clean PDF into an image-only 'scan': low dpi, grey, tilted, noisy."""
    random.seed(seed)
    img = _render(src_pdf, 110).convert("L")
    img = img.rotate(1.4, expand=True, fillcolor=235)
    px = img.load()
    w, h = img.size
    for _ in range(w * h // 60):
        x, y = random.randrange(w), random.randrange(h)
        px[x, y] = random.randint(150, 220)
    img = img.filter(ImageFilter.GaussianBlur(0.6))
    img.point(lambda p: min(255, p + 12)).save(dst_pdf, "PDF", resolution=110)


def make_photo(src_pdf, dst_jpg, seed=11):
    """Phone-photo look: rotated a few degrees, uneven lighting, warm cast, sensor noise, JPEG."""
    rng = np.random.default_rng(seed)
    img = _render(src_pdf, 150).convert("RGB")
    img = img.rotate(-3.5, expand=True, fillcolor=(120, 110, 100), resample=Image.BICUBIC)
    a = np.asarray(img, dtype=np.float32)
    h, w = a.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w]
    light = 0.62 + 0.38 * ((xx / w) * 0.6 + (1 - yy / h) * 0.4)          # darker bottom-left
    light *= 1 - 0.25 * (((xx - w * 0.8) ** 2 + (yy - h * 0.2) ** 2) / (w * w) < 0.02)  # glare edge
    a = a * light[..., None] * np.array([1.0, 0.96, 0.88])
    a += rng.normal(0, 7, a.shape)
    Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(0.7)) \
        .save(dst_jpg, "JPEG", quality=72)


# --------------------------------------------------------------------------- robustness files
def robustness_files():
    os.makedirs(ROBUST, exist_ok=True)
    W, H = A4
    c = canvas.Canvas(os.path.join(ROBUST, "R1_not_an_invoice.pdf"), pagesize=A4)
    c.setFont("Helvetica-Bold", 16)
    c.drawString(20 * mm, H - 30 * mm, "Coastal Print Works - Festive Season Catalogue")
    c.setFont("Helvetica", 10)
    for i, t in enumerate(["Dear partner,", "We are delighted to share our new range of shelf-edge labels,",
                           "wobblers and aisle banners for the festive season.",
                           "Our team will visit your stores next month to take orders.",
                           "Warm regards, Marketing Team"]):
        c.drawString(20 * mm, H - (45 + 7 * i) * mm, t)
    c.save()
    c = canvas.Canvas(os.path.join(ROBUST, "R2_blank.pdf"), pagesize=A4)
    c.showPage()
    c.save()
    c = canvas.Canvas(os.path.join(ROBUST, "R3_password_protected.pdf"), pagesize=A4,
                      encrypt=StandardEncryption("vendor123", ownerPassword="owner456", canPrint=0))
    c.drawString(20 * mm, H - 30 * mm, "TAX INVOICE  Invoice No: X-1  Total 1,000.00")
    c.save()
    rnd = random.Random(3)
    with open(os.path.join(ROBUST, "R4_corrupt.pdf"), "wb") as f:
        f.write(b"%PDF-1.4\n" + bytes(rnd.randrange(256) for _ in range(4000)))


# --------------------------------------------------------------------------- vendors
ACME = dict(vendor="Acme Office Supplies Pvt Ltd", gstin="27AABCA1234F1Z9",
            vendor_addr="Plot 14, MIDC Andheri East, Mumbai 400093",
            bank="50100234564521", ifsc="HDFC0001234", tax_mode="IGST")
BRIGHT = dict(vendor="BrightPath Logistics LLP", gstin="29AAKFB5678K1ZQ",
              vendor_addr="Survey 88, Hoskote Industrial Area, Bengaluru 562114",
              bank="91802003347765", ifsc="UTIB0000456", tax_mode="CGST+SGST")
ZENITH = dict(vendor="Zenith IT Services Pvt Ltd", gstin="07AACCZ9012M1ZY",
              vendor_addr="B-42, Okhla Phase II, New Delhi 110020",
              bank="00112233445566", ifsc="ICIC0000789", tax_mode="IGST")
SUNRISE = dict(vendor="Sunrise Packaging Pvt Ltd", gstin="29AAJCS4455K1ZR",
               vendor_addr="12/3 Peenya Industrial Area Phase 2, Bengaluru 560058",
               bank="10023004500678", ifsc="KKBK0008123", tax_mode="CGST+SGST")
COASTAL = dict(vendor="Coastal Print Works", gstin="33AAKFC7788D1Z8",
               vendor_addr="41 Ambattur Industrial Estate, Chennai 600058",
               bank="60451200987311", ifsc="IOBA0001456", tax_mode="IGST")


HOLDOUT = os.path.join(ROOT, "tests", "holdout")


def layout_stacked(path, v):
    """HOLDOUT layout D: vendor block top-right, labels ABOVE their values in a 3-column
    strip, 'Item / Hours / Rate / Amount' table, 'Total Due'. Never used to tune the reader."""
    c = canvas.Canvas(path, pagesize=A4)
    W, H = A4
    c.setFont("Helvetica-Bold", 14)
    c.drawRightString(W - 20 * mm, H - 20 * mm, v["vendor"])
    c.setFont("Helvetica", 8)
    c.drawRightString(W - 20 * mm, H - 25 * mm, v["vendor_addr"])
    c.drawRightString(W - 20 * mm, H - 29 * mm, "GSTIN " + v["gstin"])
    c.setFont("Helvetica-Bold", 26)
    c.drawString(20 * mm, H - 24 * mm, "Invoice")
    strip = [("Invoice #", v["inv_no"]), ("Date of Issue", v["date_fmt"]), ("P.O. No.", v["po"])]
    for i, (k, val) in enumerate(strip):
        x = (20 + 58 * i) * mm
        c.setFont("Helvetica", 8)
        c.setFillColor(colors.HexColor("#6b7280"))
        c.drawString(x, H - 45 * mm, k.upper())
        c.setFillColor(colors.black)
        c.setFont("Helvetica-Bold", 11)
        c.drawString(x, H - 51 * mm, val)
    c.setFont("Helvetica", 9)
    c.drawString(20 * mm, H - 63 * mm, "Billed to: " + BUYER[0] + ", " + BUYER[2])
    y = H - 80 * mm
    c.setFont("Helvetica-Bold", 9)
    for h, x, al in [("Item", 20, "l"), ("Hours", 130, "r"), ("Rate", 160, "r"), ("Amount", 190, "r")]:
        (c.drawString if al == "l" else c.drawRightString)(x * mm, y, h)
    c.setFont("Helvetica", 9)
    sub = 0
    for desc, q, r in v["lines"]:
        y -= 7 * mm
        sub += q * r
        c.drawString(20 * mm, y, desc)
        c.drawRightString(130 * mm, y, str(q))
        c.drawRightString(160 * mm, y, f"{r:,.2f}")
        c.drawRightString(190 * mm, y, f"{q * r:,.2f}")
    taxes = tax_lines(dict(v, tax_label="IGST (18%)"), sub)
    total = round(sub + sum(a for _, a in taxes), 2)
    y -= 12 * mm
    for label, val in [("Sub-Total", sub)] + taxes + [("Total Due", total)]:
        c.setFont("Helvetica-Bold" if label == "Total Due" else "Helvetica", 10)
        c.drawString(125 * mm, y, label)
        c.drawRightString(190 * mm, y, "INR " + f"{val:,.2f}")
        y -= 6 * mm
    y -= 10 * mm
    c.setFont("Helvetica", 9)
    c.drawString(20 * mm, y, f"Bank A/c Number: {v['bank']}")
    c.drawString(20 * mm, y - 5 * mm, f"IFSC: {v['ifsc']}")
    c.save()
    gt = truth(v, sub, taxes, total, v["lines"])
    gt["due_date"] = None
    return gt


def layout_keyvalue(path, v):
    """HOLDOUT layout E: right-hand key : value block with colons aligned, Western digit
    grouping, 'Bill Number', 'Purchase Order', 'Amount Payable (INR)', yyyy/mm/dd dates."""
    c = canvas.Canvas(path, pagesize=A4)
    W, H = A4
    c.setFont("Times-Bold", 18)
    c.drawString(20 * mm, H - 22 * mm, v["vendor"])
    c.setFont("Times-Roman", 9)
    c.drawString(20 * mm, H - 28 * mm, v["vendor_addr"] + "   GSTIN/UIN: " + v["gstin"])
    rows = [("Bill Number", v["inv_no"]), ("Invoice Date", v["date_fmt"]), ("Payment Due", v["due_fmt"]),
            ("Purchase Order", v["po"])]
    for i, (k, val) in enumerate(rows):
        c.setFont("Times-Bold", 10)
        c.drawRightString(150 * mm, H - (45 + 6 * i) * mm, k + " :")
        c.setFont("Times-Roman", 10)
        c.drawString(153 * mm, H - (45 + 6 * i) * mm, val)
    c.drawString(20 * mm, H - 45 * mm, "Customer")
    c.drawString(20 * mm, H - 50 * mm, BUYER[0])
    y = H - 85 * mm
    c.setFont("Times-Bold", 10)
    for h, x, al in [("Particulars", 20, "l"), ("Quantity", 125, "r"), ("Price", 155, "r"), ("Value", 190, "r")]:
        (c.drawString if al == "l" else c.drawRightString)(x * mm, y, h)
    c.setFont("Times-Roman", 10)
    sub = 0
    for desc, q, r in v["lines"]:
        y -= 7 * mm
        sub += q * r
        c.drawString(20 * mm, y, desc)
        c.drawRightString(125 * mm, y, f"{q:,}")
        c.drawRightString(155 * mm, y, f"{r:,.2f}")
        c.drawRightString(190 * mm, y, f"{q * r:,.2f}")
    taxes = [("IGST 18%", round(sub * 0.18, 2))]
    total = round(sub + taxes[0][1], 2)
    y -= 12 * mm
    for label, val in [("Taxable Amount", sub), taxes[0], ("Amount Payable (INR)", total)]:
        c.setFont("Times-Bold", 10)
        c.drawRightString(150 * mm, y, label)
        c.setFont("Times-Roman", 10)
        c.drawRightString(190 * mm, y, f"{val:,.2f}")
        y -= 6 * mm
    c.drawString(20 * mm, y - 10 * mm, f"Please remit to Account No. {v['bank']} (IFSC {v['ifsc']})")
    c.save()
    gt = truth(v, sub, taxes, total, v["lines"])
    gt["due_date"] = v["due_iso"]
    return gt


def holdout():
    """Invoices in layouts the reader was never tuned on. Evaluate, don't tune."""
    os.makedirs(HOLDOUT, exist_ok=True)
    h = lambda n: os.path.join(HOLDOUT, n)
    sets = []
    gt = layout_stacked(h("H1_stacked_zenith.pdf"), dict(ZENITH, inv_no="ZIT/H/0093", date="14-Nov-2026",
        date_fmt="Nov 14, 2026", po="PO-2026-1004",
        lines=[("L2 desktop support - onsite", 40, 650), ("Network audit, Bengaluru office", 1, 9500)]))
    sets.append(("H1_stacked_zenith.pdf", gt))
    gt = layout_keyvalue(h("H2_keyvalue_acme.pdf"), dict(ACME, inv_no="AOS-26-11-0412", date="19-Nov-2026",
        date_fmt="2026/11/19", due_fmt="2026/12/19", due_iso="2026-12-19", po="PO-2026-1001",
        lines=[("Whiteboard markers (box of 10)", 60, 340), ("Ring binders A4", 200, 85)]))
    sets.append(("H2_keyvalue_acme.pdf", gt))
    with tempfile.TemporaryDirectory() as td:
        clean = os.path.join(td, "h3.pdf")
        gt = layout_stacked(clean, dict(SUNRISE, tax_mode="IGST", inv_no="SPPL-H-551", date="22-Nov-2026",
            date_fmt="Nov 22, 2026", po="PO-2026-1006",
            lines=[("Packing supervision (Nov)", 30, 700)]))
        make_scanned(clean, h("H3_stacked_scan_sunrise.pdf"), seed=21)
    gt["is_scanned"] = True
    sets.append(("H3_stacked_scan_sunrise.pdf", gt))
    for name, gt in sets:
        with open(h(name.rsplit(".", 1)[0] + ".json"), "w") as f:
            json.dump(gt, f, indent=2)


def save_truth(name, gt, notes, conf=0.99):
    os.makedirs(GT_DIR, exist_ok=True)
    os.makedirs(FIX_DIR, exist_ok=True)
    stem = name.rsplit(".", 1)[0]
    with open(os.path.join(GT_DIR, stem + ".json"), "w") as f:
        json.dump(gt, f, indent=2)
    fx = dict(gt)
    fields = ["vendor_name", "vendor_gstin", "invoice_number", "invoice_date", "due_date", "po_number",
              "vendor_bank_account", "vendor_ifsc", "subtotal", "tax_amount", "total_amount"]
    fx["field_confidence"] = {k: (conf if gt.get(k) not in (None, "") else 0.0) for k in fields}
    fx["extraction_notes"] = notes
    with open(os.path.join(FIX_DIR, stem + ".json"), "w") as f:
        json.dump(fx, f, indent=2)


def main():
    os.makedirs(OUT, exist_ok=True)
    p = lambda n: os.path.join(OUT, n)

    # 1. Happy path: explicit PO, total 0.5% over PO (inside tolerance)
    gt = layout_classic(p("01_happy_acme.pdf"), dict(ACME, inv_no="INV-A-7781", date="03-Nov-2026",
        due="03-Dec-2026", po="PO-2026-1001", lines=[
            ("HP 88A toner cartridge", 20, 2450), ("A4 copier paper (ream, 75gsm)", 150, 230),
            ("Desk stationery kit", 34, 500)]))
    save_truth("01_happy_acme.pdf", gt, "Clean digital invoice.")

    # 2 + 3. Split PO: two invoices against one PO; the second over-bills (intra-state: CGST+SGST)
    gt = layout_classic(p("02_split_part1_brightpath.pdf"), dict(BRIGHT, inv_no="BP/26/0451",
        date="16-Nov-2026", due="16-Dec-2026", po="PO-2026-1002",
        lines=[("FTL freight, Hoskote DC to stores (1-15 Nov)", 24, 12500)]))
    save_truth("02_split_part1_brightpath.pdf", gt, "Clean digital invoice.")
    gt = layout_classic(p("03_split_part2_brightpath.pdf"), dict(BRIGHT, inv_no="BP/26/0467",
        date="28-Nov-2026", due="28-Dec-2026", po="PO-2026-1002",
        lines=[("FTL freight, Hoskote DC to stores (16-30 Nov)", 20, 12500)]))
    save_truth("03_split_part2_brightpath.pdf", gt, "Clean digital invoice.")

    # 4. Duplicate: same invoice no. re-sent with a different layout, bundled lines
    gt = layout_minimal(p("04_duplicate_acme_resend.pdf"), dict(ACME, inv_no="INV-A-7781",
        date="03-Nov-2026", po="PO-2026-1001", title="PAYMENT REMINDER - INVOICE COPY",
        body="Kindly arrange payment for the invoice below at the earliest.",
        bundle_desc="Office supplies as per order (toner, paper, stationery kits)",
        lines=[("x", 1, 100500)]))
    save_truth("04_duplicate_acme_resend.pdf", gt, "Labelled as a payment reminder / invoice copy.")

    # 5. Scanned image, no PO reference anywhere
    with tempfile.TemporaryDirectory() as td:
        clean = os.path.join(td, "z.pdf")
        gt = layout_minimal(clean, dict(ZENITH, inv_no="ZIT-2611", date="21-Nov-2026",
            bundle_desc="Laptop provisioning & imaging - 40 units", lines=[("x", 40, 5000)]))
        make_scanned(clean, p("05_scanned_zenith_no_po.pdf"))
    gt["is_scanned"] = True
    save_truth("05_scanned_zenith_no_po.pdf", gt, "Scanned, slightly tilted image. No purchase order reference "
                                                  "printed.", conf=0.93)

    # 6. Bank account on invoice differs from vendor master (fraud signal)
    gt = layout_classic(p("06_bank_change_zenith.pdf"), dict(ZENITH, inv_no="ZIT-2618",
        date="25-Nov-2026", due="25-Dec-2026", po="PO-2026-1004",
        bank="77889900112233", ifsc="YESB0000321",
        bank_note="Please note: our bank account has changed. Use the details below.",
        lines=[("Helpdesk support retainer - Dec 2026", 1, 50000)]))
    save_truth("06_bank_change_zenith.pdf", gt, "Invoice says the vendor's bank account has changed.")

    # 7. (new) Missing invoice number - two-column layout
    gt = layout_columns(p("07_missing_invoice_no.pdf"), dict(COASTAL, inv_no=None, date="12-Nov-2026",
        po="PO-2026-1007", lines=[("Shelf-edge labels 38x21mm (roll of 1000)", 20, 1200),
                                  ("Wobbler POS print, A5", 400, 40)]))
    save_truth("07_missing_invoice_no.pdf", gt, "No invoice/bill number printed anywhere.")

    # 8. (new) Line items don't add up to the printed subtotal
    gt = layout_columns(p("08_lines_dont_add_up.pdf"), dict(COASTAL, inv_no="CPW/26/1187", date="18-Nov-2026",
        po="PO-2026-1007", printed_subtotal=30000,
        lines=[("Price-point stickers (pack of 500)", 50, 300), ("Aisle banner 6x2 ft", 12, 1100)]))
    save_truth("08_lines_dont_add_up.pdf", gt, "Printed subtotal does not equal the sum of the lines.")

    # 9. (new) Amounts without decimals, 'Grand Total' label - happy path for Sunrise
    gt = layout_classic(p("09_grand_total_no_decimals.pdf"), dict(SUNRISE, inv_no="SPPL/2026/311",
        date="05-Nov-2026", due="05-Dec-2026", po="PO-2026-1005", decimals=False, total_label="Grand Total",
        lines=[("Corrugated carton 5-ply 18x12x12 in", 1500, 100)]))
    save_truth("09_grand_total_no_decimals.pdf", gt, "Amounts printed without decimals.")

    # 10. (new) Near-duplicate: same vendor + same amount, new number, 10 days later
    gt = layout_classic(p("10_near_duplicate_sunrise.pdf"), dict(SUNRISE, inv_no="SPPL/2026/347",
        date="15-Nov-2026", due="15-Dec-2026", po="PO-2026-1005", decimals=False, total_label="Grand Total",
        lines=[("Corrugated carton 5-ply 18x12x12 in", 1500, 100)]))
    save_truth("10_near_duplicate_sunrise.pdf", gt, "Same amount as SPPL/2026/311, new invoice number.")

    # 11. (new) Phone photo of a two-column invoice (rotated, uneven light) - content is clean
    with tempfile.TemporaryDirectory() as td:
        clean = os.path.join(td, "c.pdf")
        gt = layout_columns(clean, dict(COASTAL, inv_no="CPW/26/1190", date="24-Nov-2026", po="PO-2026-1007",
            lines=[("Shelf-edge labels 38x21mm (roll of 1000)", 10, 2000)]))
        make_photo(clean, p("11_photo_coastal.jpg"))
    gt["is_scanned"] = True
    save_truth("11_photo_coastal.jpg", gt, "Phone photo: tilted, uneven lighting.", conf=0.9)

    # 12. (new) Credit note: must never be "approved for payment"
    gt = layout_classic(p("12_credit_note_sunrise.pdf"), dict(SUNRISE, title="CREDIT NOTE", number_label="Credit Note No:",
        document_type="credit_note", inv_no="SPPL/CN/2026/014", date="26-Nov-2026", due="26-Dec-2026",
        po="PO-2026-1005", decimals=False,
        lines=[("Credit: damaged cartons returned (ref SPPL/2026/311)", 150, 100)]))
    save_truth("12_credit_note_sunrise.pdf", gt, "Credit note, not an invoice.")

    # 13. (new) Invoice in USD: amounts can't be compared with INR POs
    gt = layout_classic(p("13_usd_zenith.pdf"), dict(ZENITH, currency="USD", inv_no="ZIT-USD-0042",
        date="27-Nov-2026", due="27-Dec-2026", po="PO-2026-1004",
        lines=[("Cloud backup licence, annual (50 seats)", 50, 24)]))
    save_truth("13_usd_zenith.pdf", gt, "Amounts in USD.")

    # 14. (new) Headed with one vendor's name, but another vendor's GSTIN and bank (impersonation)
    gt = layout_classic(p("14_name_gstin_mismatch.pdf"), dict(ACME, vendor=BRIGHT["vendor"],
        vendor_addr=BRIGHT["vendor_addr"], inv_no="BP/26/0490", date="29-Nov-2026", due="29-Dec-2026",
        po="PO-2026-1002", lines=[("FTL freight, Hoskote DC to stores (Dec advance)", 4, 12500)]))
    save_truth("14_name_gstin_mismatch.pdf", gt, "Name says BrightPath; GSTIN and bank are Acme's.")

    # Robustness: multi-page invoice (Sunrise, second PO) + files that must not crash anything
    robustness_files()
    tapes = [(f"BOPP tape 48mm x 65m, {c}", 40, 150) for c in
             ("clear", "brown", "printed 'Fragile'", "printed 'Northwind'")] + \
            [(f"Stretch film 23 micron, {w}", 10, 900) for w in ("500mm", "450mm")] + \
            [(f"Tamper-evident seal, batch {b}", 500, 9) for b in ("A", "B", "C", "D")] + \
            [("Void-security tape 25mm", 60, 250), ("Corner protectors 50mm", 500, 12)]
    gt = layout_classic(os.path.join(ROBUST, "R5_multipage_sunrise.pdf"), dict(SUNRISE, inv_no="SPPL/2026/352",
        date="20-Nov-2026", due="20-Dec-2026", po="PO-2026-1006", rows_per_page=8, lines=tapes))
    save_truth("R5_multipage_sunrise.pdf", gt, "Two-page invoice; totals on page 2.")
    holdout()
    print("Wrote:", sorted(os.listdir(OUT)), sorted(os.listdir(ROBUST)), sorted(os.listdir(HOLDOUT)))


if __name__ == "__main__":
    main()
