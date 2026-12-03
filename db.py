"""SQLite storage: run history + the PO ledger (how much has been billed per PO)."""
import csv
import json
import os
import sqlite3
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("INVOICE_DB", os.path.join(BASE, "runs.db"))
DATA = os.path.join(BASE, "data")


def connect(path=None):
    con = sqlite3.connect(path or DB_PATH, check_same_thread=False)
    con.row_factory = sqlite3.Row
    _init(con)
    return con


def _init(con):
    con.executescript("""
    CREATE TABLE IF NOT EXISTS runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at TEXT, duration_ms INTEGER, filename TEXT, file_hash TEXT,
        vendor_id TEXT, vendor_name TEXT, invoice_number TEXT, invoice_key TEXT,
        po_number TEXT, total REAL, decision TEXT, final_decision TEXT,
        reasons TEXT, stages TEXT, extraction TEXT,
        reviewer_note TEXT, reviewed_at TEXT
    );
    CREATE TABLE IF NOT EXISTS po_ledger (
        po_number TEXT PRIMARY KEY, vendor_id TEXT, description TEXT,
        po_amount REAL, billed_to_date REAL, status TEXT
    );
    """)
    if con.execute("SELECT COUNT(*) FROM po_ledger").fetchone()[0] == 0:
        _seed_pos(con)
    con.commit()


def _seed_pos(con):
    with open(os.path.join(DATA, "purchase_orders.csv")) as f:
        for r in csv.DictReader(f):
            con.execute("INSERT OR REPLACE INTO po_ledger VALUES (?,?,?,?,?,?)",
                        (r["po_number"], r["vendor_id"], r["description"],
                         float(r["po_amount"]), float(r["billed_to_date"]), r["status"]))


def reset(con):
    """Clear run history and restore POs to their starting balances."""
    con.execute("DELETE FROM runs")
    con.execute("DELETE FROM po_ledger")
    con.execute("DELETE FROM sqlite_sequence WHERE name='runs'")
    _seed_pos(con)
    con.commit()


def vendors():
    with open(os.path.join(DATA, "vendors.csv")) as f:
        return list(csv.DictReader(f))


def pos(con):
    return [dict(r) for r in con.execute("SELECT * FROM po_ledger ORDER BY po_number")]


def get_po(con, po_number):
    r = con.execute("SELECT * FROM po_ledger WHERE po_number=?", (po_number,)).fetchone()
    return dict(r) if r else None


def add_billing(con, po_number, amount):
    po = get_po(con, po_number)
    billed = po["billed_to_date"] + amount
    status = "closed" if billed >= po["po_amount"] - 1 else po["status"]
    con.execute("UPDATE po_ledger SET billed_to_date=?, status=? WHERE po_number=?",
                (billed, status, po_number))


def find_prior(con, vendor_id, invoice_key, file_hash):
    """Earlier runs that were not rejected - candidates for a duplicate."""
    rows = con.execute(
        """SELECT id, filename, file_hash, final_decision, started_at FROM runs
           WHERE final_decision IN ('APPROVE','HOLD')
             AND ((vendor_id=? AND invoice_key=?) OR file_hash=?)
           ORDER BY id""", (vendor_id, invoice_key, file_hash)).fetchall()
    return [dict(r) for r in rows]


def save_run(con, rec):
    cur = con.execute(
        """INSERT INTO runs (started_at, duration_ms, filename, file_hash, vendor_id,
           vendor_name, invoice_number, invoice_key, po_number, total, decision,
           final_decision, reasons, stages, extraction)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rec["started_at"], rec["duration_ms"], rec["filename"], rec["file_hash"],
         rec.get("vendor_id"), rec.get("vendor_name"), rec.get("invoice_number"),
         rec.get("invoice_key"), rec.get("po_number"), rec.get("total"),
         rec["decision"], rec["decision"], json.dumps(rec["reasons"]),
         json.dumps(rec["stages"]), json.dumps(rec.get("extraction"))))
    if rec["decision"] == "APPROVE" and rec.get("po_number"):
        add_billing(con, rec["po_number"], rec["total"])
    con.commit()
    return cur.lastrowid


def runs(con):
    out = []
    for r in con.execute("SELECT * FROM runs ORDER BY id DESC"):
        d = dict(r)
        for k in ("reasons", "stages", "extraction"):
            d[k] = json.loads(d[k]) if d[k] else None
        out.append(d)
    return out


def review(con, run_id, action, note, po_number=None):
    """Human-in-the-loop: resolve a HOLD as APPROVE or REJECT."""
    run = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if not run or run["final_decision"] != "HOLD":
        return False
    po = po_number or run["po_number"]
    if action == "APPROVE" and po and get_po(con, po):
        add_billing(con, po, run["total"] or 0)
    con.execute("UPDATE runs SET final_decision=?, reviewer_note=?, reviewed_at=?, po_number=? WHERE id=?",
                (action, note, datetime.now().isoformat(timespec="seconds"), po, run_id))
    con.commit()
    return True
