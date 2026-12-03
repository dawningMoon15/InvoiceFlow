"""SQLite storage: run history, the PO ledger (+ one billing entry per approved invoice),
and the original documents (so a reviewer can see the page next to the fields)."""
import csv
import json
import os
import sqlite3
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("INVOICE_DB", os.path.join(BASE, "runs.db"))
DATA = os.path.join(BASE, "data")

# Columns added after the first version; created on start-up if an older runs.db exists.
_RUN_COLUMNS = {
    "invoice_date": "TEXT", "engine": "TEXT", "ai_called": "INTEGER", "reason_codes": "TEXT",
    "reviewer": "TEXT", "system_po_number": "TEXT",
}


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
    CREATE TABLE IF NOT EXISTS po_billings (
        id INTEGER PRIMARY KEY AUTOINCREMENT, po_number TEXT, run_id INTEGER,
        amount REAL, at TEXT, source TEXT
    );
    CREATE TABLE IF NOT EXISTS documents (
        run_id INTEGER PRIMARY KEY, filename TEXT, data BLOB
    );
    """)
    have = {r["name"] for r in con.execute("PRAGMA table_info(runs)")}
    for col, typ in _RUN_COLUMNS.items():
        if col not in have:
            con.execute(f"ALTER TABLE runs ADD COLUMN {col} {typ}")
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
    for t in ("runs", "po_ledger", "po_billings", "documents"):
        con.execute(f"DELETE FROM {t}")
    con.execute("DELETE FROM sqlite_sequence WHERE name IN ('runs','po_billings')")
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


def add_billing(con, po_number, amount, run_id=None, source="auto"):
    po = get_po(con, po_number)
    billed = po["billed_to_date"] + amount
    status = "closed" if billed >= po["po_amount"] - 1 else po["status"]
    con.execute("UPDATE po_ledger SET billed_to_date=?, status=? WHERE po_number=?",
                (billed, status, po_number))
    con.execute("INSERT INTO po_billings (po_number, run_id, amount, at, source) VALUES (?,?,?,?,?)",
                (po_number, run_id, amount, datetime.now().isoformat(timespec="seconds"), source))


def find_prior(con, vendor_id, invoice_key, file_hash):
    """Earlier runs that were not rejected - candidates for an exact duplicate."""
    rows = con.execute(
        """SELECT id, filename, file_hash, invoice_key, final_decision, started_at FROM runs
           WHERE final_decision IN ('APPROVE','HOLD')
             AND ((vendor_id=? AND invoice_key=?) OR file_hash=?)
           ORDER BY id""", (vendor_id, invoice_key, file_hash)).fetchall()
    return [dict(r) for r in rows]


def find_near_duplicates(con, vendor_id, total, invoice_date, invoice_key, window_days, slack):
    """Same vendor + same total (± slack) within window_days, different invoice number."""
    if not vendor_id or total is None:
        return []
    rows = con.execute(
        """SELECT id, filename, invoice_number, invoice_key, invoice_date, total, final_decision, started_at
           FROM runs WHERE final_decision IN ('APPROVE','HOLD') AND vendor_id=?
             AND total IS NOT NULL AND ABS(total - ?) <= ?""", (vendor_id, total, slack)).fetchall()
    out = []
    ref = _day(invoice_date) or datetime.now().date()
    for r in rows:
        r = dict(r)
        if invoice_key and r["invoice_key"] == invoice_key:
            continue                                   # that's an exact duplicate, handled elsewhere
        other = _day(r["invoice_date"]) or _day((r["started_at"] or "")[:10])
        if other is None or abs((ref - other).days) <= window_days:
            r["days_apart"] = abs((ref - other).days) if other else None
            out.append(r)
    return out


def _day(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date() if s else None
    except ValueError:
        return None


def save_run(con, rec, file_bytes=None):
    cur = con.execute(
        """INSERT INTO runs (started_at, duration_ms, filename, file_hash, vendor_id,
           vendor_name, invoice_number, invoice_key, po_number, total, decision,
           final_decision, reasons, stages, extraction, invoice_date, engine, ai_called,
           reason_codes, system_po_number)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rec["started_at"], rec["duration_ms"], rec["filename"], rec["file_hash"],
         rec.get("vendor_id"), rec.get("vendor_name"), rec.get("invoice_number"),
         rec.get("invoice_key"), rec.get("po_number"), rec.get("total"),
         rec["decision"], rec["decision"], json.dumps(rec["reasons"]),
         json.dumps(rec["stages"], default=str), json.dumps(rec.get("extraction"), default=str),
         rec.get("invoice_date"), rec.get("engine"), 1 if rec.get("ai_called") else 0,
         json.dumps(rec.get("reason_codes") or []), rec.get("po_number")))
    run_id = cur.lastrowid
    if file_bytes:
        con.execute("INSERT OR REPLACE INTO documents VALUES (?,?,?)", (run_id, rec["filename"], file_bytes))
    if rec["decision"] == "APPROVE" and rec.get("po_number") and get_po(con, rec["po_number"]):
        add_billing(con, rec["po_number"], rec["total"] or 0, run_id, "auto")
    con.commit()
    return run_id


def runs(con):
    out = []
    for r in con.execute("SELECT * FROM runs ORDER BY id DESC"):
        d = dict(r)
        for k in ("reasons", "stages", "extraction", "reason_codes"):
            d[k] = json.loads(d[k]) if d.get(k) else ([] if k in ("reasons", "reason_codes") else None)
        out.append(d)
    return out


def get_run(con, run_id):
    return next((r for r in runs(con) if r["id"] == run_id), None)


def document(con, run_id):
    r = con.execute("SELECT filename, data FROM documents WHERE run_id=?", (run_id,)).fetchone()
    return (r["filename"], bytes(r["data"])) if r else (None, None)


def review(con, run_id, action, note, po_number=None, reviewer=None):
    """Human-in-the-loop: resolve a HOLD as APPROVE or REJECT.
    Returns (ok, message). The system decision stays in `decision`; the human's in
    `final_decision`, with reviewer, time, note and the PO actually charged."""
    run = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if not run or run["final_decision"] != "HOLD":
        return False, "Only invoices on HOLD can be reviewed."
    if action not in ("APPROVE", "REJECT"):
        return False, "Action must be APPROVE or REJECT."
    if not (note or "").strip():
        return False, "A reviewer note is required."
    po = po_number or run["po_number"]
    if action == "APPROVE":
        p = get_po(con, po) if po else None
        if not p:
            return False, "Pick the PO this invoice should be charged to."
        if run["vendor_id"] and p["vendor_id"] != run["vendor_id"]:
            return False, f"{po} belongs to another vendor ({p['vendor_id']})."
        if p["status"] != "open":
            return False, f"{po} is {p['status']}; it can't take more billing."
        add_billing(con, po, run["total"] or 0, run_id, "review")
    con.execute("""UPDATE runs SET final_decision=?, reviewer_note=?, reviewed_at=?, po_number=?, reviewer=?
                   WHERE id=?""",
                (action, note.strip(), datetime.now().isoformat(timespec="seconds"),
                 po if action == "APPROVE" else run["po_number"], (reviewer or "").strip() or "AP reviewer",
                 run_id))
    con.commit()
    return True, f"Run #{run_id}: HOLD → {action}."


def hold_age_days(started_at, now=None):
    try:
        t = datetime.fromisoformat(started_at)
    except (TypeError, ValueError):
        return None
    return max(0, ((now or datetime.now()) - t) // timedelta(days=1))
