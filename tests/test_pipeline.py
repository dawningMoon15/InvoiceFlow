"""Runs the full demo script in order and checks each decision.

Run:  python tests/test_pipeline.py
Uses the offline extraction cache, so no API key is needed.
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import db  # noqa: E402
import extractor  # noqa: E402
import pipeline  # noqa: E402

EXPECTED = [
    ("01_happy_acme.pdf", "APPROVE"),
    ("02_split_part1_brightpath.pdf", "APPROVE"),
    ("03_split_part2_brightpath.pdf", "HOLD"),      # over-bills remaining PO balance
    ("04_duplicate_acme_resend.pdf", "REJECT"),     # same invoice no., different layout
    ("05_scanned_zenith_no_po.pdf", "HOLD"),        # PO inferred -> human confirms
    ("06_bank_change_zenith.pdf", "HOLD"),          # bank account changed
    ("01_happy_acme.pdf", "REJECT"),                # identical file re-uploaded
]


def run_one(con, name, extract=extractor.cached_extract):
    with open(os.path.join(ROOT, "sample_invoices", name), "rb") as f:
        b = f.read()
    events = list(pipeline.run(b, name, extract, con))
    return events[-1]["record"]


def main():
    tmp = tempfile.mktemp(suffix=".db")
    con = db.connect(tmp)
    ok = True
    for name, want in EXPECTED:
        rec = run_one(con, name)
        mark = "OK " if rec["decision"] == want else "FAIL"
        ok &= rec["decision"] == want
        print(f"[{mark}] {name:34s} -> {rec['decision']:7s} (want {want})")
        for r in rec["reasons"]:
            print(f"        {r['level']:6s} {r['stage']}: {r['msg']}")

    # Edge: extraction service fails -> HOLD, not crash
    def boom(b, n):
        raise extractor.ExtractionError("HTTP 503: model overloaded")
    rec = run_one(con, "02_split_part1_brightpath.pdf", boom)
    print(f"[{'OK ' if rec['decision'] == 'HOLD' else 'FAIL'}] AI outage -> {rec['decision']}")
    ok &= rec["decision"] == "HOLD"

    # Human review: approve the scanned invoice with the inferred PO
    scanned = next(r for r in db.runs(con) if r["filename"].startswith("05"))
    db.review(con, scanned["id"], "APPROVE", "Confirmed with Zenith: PO-2026-1003")
    po = db.get_po(con, "PO-2026-1003")
    print(f"[{'OK ' if po['status'] == 'closed' else 'FAIL'}] review approve -> PO-1003 billed "
          f"{po['billed_to_date']}, status {po['status']}")
    ok &= po["status"] == "closed"
    print(json.dumps([dict(p) for p in db.pos(con)], indent=0)[:600])
    os.remove(tmp)
    print("\nALL PASSED" if ok else "\nSOME FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
