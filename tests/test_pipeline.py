"""Runs the full demo script in order and checks each decision and its reason codes.

Run:  python tests/test_pipeline.py             (offline backup - no API key, no OCR needed)
      python tests/test_pipeline.py --local     (same sequence through the built-in reader)
"""
import os
import sys
import tempfile
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import db  # noqa: E402
import extractor  # noqa: E402
import local_extractor  # noqa: E402
import pipeline  # noqa: E402

TODAY = date(2026, 12, 3)          # pin "today" so date rules don't drift as the calendar moves

# (file, expected decision, reason codes that must be present)
EXPECTED = [
    ("01_happy_acme.pdf", "APPROVE", []),
    ("02_split_part1_brightpath.pdf", "APPROVE", []),
    ("03_split_part2_brightpath.pdf", "HOLD", ["OVER_PO_BALANCE"]),
    ("05_scanned_zenith_no_po.pdf", "HOLD", ["PO_INFERRED", "TAX_TYPE_MISMATCH"]),
    ("04_duplicate_acme_resend.pdf", "REJECT", ["DUP_INVOICE_KEY", "TAX_TYPE_MISMATCH"]),
    ("06_bank_change_zenith.pdf", "HOLD", ["BANK_MISMATCH"]),
    ("01_happy_acme.pdf", "REJECT", ["DUP_FILE"]),                    # identical file re-uploaded
    ("07_missing_invoice_no.pdf", "HOLD", ["MISSING_FIELD"]),
    ("08_lines_dont_add_up.pdf", "HOLD", ["MATH_MISMATCH"]),
    ("09_grand_total_no_decimals.pdf", "APPROVE", []),
    ("10_near_duplicate_sunrise.pdf", "HOLD", ["NEAR_DUPLICATE"]),
    ("11_photo_coastal.jpg", "APPROVE", []),
    ("12_credit_note_sunrise.pdf", "HOLD", ["CREDIT_NOTE"]),              # never "approved for payment"
    ("13_usd_zenith.pdf", "HOLD", ["CURRENCY_MISMATCH"]),                 # USD isn't compared with INR POs
    ("14_name_gstin_mismatch.pdf", "HOLD", ["VENDOR_NAME_MISMATCH", "PO_WRONG_VENDOR"]),   # impersonation
]


def run_one(con, name, extract=extractor.cached_extract, folder="sample_invoices"):
    with open(os.path.join(ROOT, folder, name), "rb") as f:
        b = f.read()
    events = list(pipeline.run(b, name, extract, con, today=TODAY))
    return events[-1]["record"]


def check(label, ok):
    print(f"[{'OK ' if ok else 'FAIL'}] {label}")
    return ok


def main(local=False):
    engine = local_extractor.extract if local else extractor.cached_extract
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    con = db.connect(tmp)
    ok = True
    for name, want, codes in EXPECTED:
        rec = run_one(con, name, engine)
        good = rec["decision"] == want and all(c in rec["reason_codes"] for c in codes)
        ok &= check(f"{name:34s} -> {rec['decision']:7s} (want {want}) codes={rec['reason_codes']}", good)
        if not good:
            for r in rec["reasons"]:
                print(f"        {r['level']:6s} {r['code']:18s} {r['stage']}: {r['msg']}")

    # Extraction service fails -> HOLD, not crash
    def boom(b, n):
        raise extractor.ExtractionError("HTTP 503: model overloaded")
    rec = run_one(con, "02_split_part1_brightpath.pdf", boom)
    ok &= check(f"AI outage -> {rec['decision']} {rec['reason_codes']}",
                rec["decision"] == "HOLD" and "EXTRACTION_FAILED" in rec["reason_codes"])

    # A stage that throws -> STAGE_ERROR HOLD, run still saved
    def weird(b, n):
        x, m = extractor.cached_extract(b, "09_grand_total_no_decimals.pdf")
        x["line_items"] = [{"description": "bad", "quantity": "ten", "unit_price": 5, "amount": 50}]
        return x, m
    fd2, tmp2 = tempfile.mkstemp(suffix=".db")
    os.close(fd2)
    con2 = db.connect(tmp2)
    rec = run_one(con2, "09_grand_total_no_decimals.pdf", weird)
    saved = db.get_run(con2, rec["id"]) if rec["id"] else None
    ok &= check(f"stage exception -> {rec['decision']} {rec['reason_codes']} saved as run #{rec['id']}",
                rec["decision"] == "HOLD" and "STAGE_ERROR" in rec["reason_codes"] and saved is not None)
    con2.close()
    os.remove(tmp2)

    # Human review: approve the scanned invoice with the inferred PO
    scanned = next(r for r in db.runs(con) if r["filename"].startswith("05"))
    good, msg = db.review(con, scanned["id"], "APPROVE", "Confirmed with Zenith: PO-2026-1003", "PO-2026-1003",
                          reviewer="Test reviewer")
    po = db.get_po(con, "PO-2026-1003")
    after = db.get_run(con, scanned["id"])
    ok &= check(f"review approve -> {msg} PO-1003 billed {po['billed_to_date']:.0f}, {po['status']}; "
                f"before={after['decision']} after={after['final_decision']} by {after['reviewer']}",
                good and po["status"] == "closed" and after["decision"] == "HOLD"
                and after["final_decision"] == "APPROVE" and after["reviewer"] == "Test reviewer")

    # Review guards: no note, PO of another vendor
    hold = next(r for r in db.runs(con) if r["final_decision"] == "HOLD" and r["vendor_id"] == "V002")
    g1, _ = db.review(con, hold["id"], "APPROVE", "", "PO-2026-1002")
    g2, m2 = db.review(con, hold["id"], "APPROVE", "ok", "PO-2026-1001")
    ok &= check(f"review guards (empty note / other vendor's PO refused): {m2}", not g1 and not g2)

    # TDS: BrightPath freight 194C @2% on taxable 3,00,000
    bp = next(r for r in reversed(db.runs(con)) if r["filename"].startswith("02"))
    ok &= check(f"TDS on 02: {bp['tds_section']} {bp['tds_amount']:.0f}, net {bp['net_payable']:.0f}",
                bp["tds_section"] == "194C" and bp["tds_amount"] == 6000 and bp["net_payable"] == 348000)

    # Credit note: PO-1005 billing untouched by it, and it can't be approved
    cn = next(r for r in db.runs(con) if r["filename"].startswith("12"))
    g, m = db.review(con, cn["id"], "APPROVE", "trying", "PO-2026-1005", reviewer="A")
    ok &= check(f"credit note can't be approved: {m}", not g)

    # Bank change (06): blocked without controls, blocked with the same second name, allowed with full controls
    bc = next(r for r in db.runs(con) if r["filename"].startswith("06"))
    full = {"callback_confirmed": True, "callback_contact": "R. Mehta, +91 11 4000 1234 (master)",
            "second_approver": "Priya (AP manager)", "pay_to": "invoice"}
    g1, m1 = db.review(con, bc["id"], "APPROVE", "ok", "PO-2026-1004", reviewer="Navya")
    g2, m2 = db.review(con, bc["id"], "APPROVE", "ok", "PO-2026-1004", reviewer="Navya",
                       controls=dict(full, second_approver="navya"))
    g3, m3 = db.review(con, bc["id"], "APPROVE", "Called on master number; new account confirmed.", "PO-2026-1004",
                       reviewer="Navya", controls=full)
    after = db.get_run(con, bc["id"])
    ok &= check(f"bank change: no controls -> refused ({m1}); same 2nd approver -> refused; full -> {m3} "
                f"pay to …{(after['pay_to_account'] or '')[-4:]}",
                not g1 and not g2 and g3 and after["pay_to_account"] == "77889900112233"
                and after["review_controls"]["second_approver"] == "Priya (AP manager)")

    # Payment file: every approval, net of TDS, with the account to pay and who approved
    rows = {r["run_id"]: r for r in db.payment_rows(con)}
    r06 = rows.get(bc["id"], {})
    ok &= check(f"payment file: {len(rows)} rows; 06 net {r06.get('net_payable')} to …"
                f"{str(r06.get('pay_to_account'))[-4:]} by {r06.get('approved_by')}",
                r06.get("net_payable") == 58000 and r06.get("approved_by") == "Navya + Priya (AP manager)"
                and all(r["gross_amount"] > 0 for r in rows.values()))

    os.remove(tmp)
    print("\nALL PASSED" if ok else "\nSOME FAILED")
    return ok


if __name__ == "__main__":
    sys.exit(0 if main(local="--local" in sys.argv) else 1)
