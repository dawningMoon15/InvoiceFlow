"""SQLite storage: run history, the PO ledger (+ one billing entry per approved invoice),
and the original documents (so a reviewer can see the page next to the fields)."""
import csv
import json
import os
import sqlite3
from datetime import datetime, timedelta

import validators as V

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("INVOICE_DB", os.path.join(BASE, "runs.db"))
DATA = os.path.join(BASE, "data")

# Columns added after the first version; created on start-up if an older runs.db exists.
_RUN_COLUMNS = {
    "invoice_date": "TEXT", "engine": "TEXT", "ai_called": "INTEGER", "reason_codes": "TEXT",
    "reviewer": "TEXT", "system_po_number": "TEXT",
    "tds_section": "TEXT", "tds_amount": "REAL", "net_payable": "REAL", "pay_by": "TEXT",
    "review_controls": "TEXT", "pay_to_account": "TEXT", "pay_to_ifsc": "TEXT",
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
    """Charge an approved invoice to a PO. Only positive amounts: a credit note or zero bill must
    never reduce what's been billed (that would quietly create headroom on the PO)."""
    if amount is None or amount <= 0:
        raise ValueError(f"Refusing to bill {amount!r} to {po_number}: only positive invoice totals can be charged.")
    po = get_po(con, po_number)
    billed = po["billed_to_date"] + amount
    status = "closed" if billed >= po["po_amount"] - 1 else po["status"]
    con.execute("UPDATE po_ledger SET billed_to_date=?, status=? WHERE po_number=?",
                (billed, status, po_number))
    con.execute("INSERT INTO po_billings (po_number, run_id, amount, at, source) VALUES (?,?,?,?,?)",
                (po_number, run_id, amount, V.now_local().isoformat(timespec="seconds"), source))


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
    ref = _day(invoice_date) or V.today_local()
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
           reason_codes, system_po_number, tds_section, tds_amount, net_payable, pay_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rec["started_at"], rec["duration_ms"], rec["filename"], rec["file_hash"],
         rec.get("vendor_id"), rec.get("vendor_name"), rec.get("invoice_number"),
         rec.get("invoice_key"), rec.get("po_number"), rec.get("total"),
         rec["decision"], rec["decision"], json.dumps(rec["reasons"]),
         json.dumps(rec["stages"], default=str), json.dumps(rec.get("extraction"), default=str),
         rec.get("invoice_date"), rec.get("engine"), 1 if rec.get("ai_called") else 0,
         json.dumps(rec.get("reason_codes") or []), rec.get("po_number"), rec.get("tds_section"),
         rec.get("tds_amount") or 0, rec.get("net_payable"), rec.get("pay_by")))
    run_id = cur.lastrowid
    if file_bytes:
        con.execute("INSERT OR REPLACE INTO documents VALUES (?,?,?)", (run_id, rec["filename"], file_bytes))
    if rec["decision"] == "APPROVE" and (rec.get("total") or 0) > 0:
        vend = next((v for v in vendors() if v["vendor_id"] == rec.get("vendor_id")), None)
        if vend:                                   # straight-through: pay the account on file
            con.execute("UPDATE runs SET pay_to_account=?, pay_to_ifsc=? WHERE id=?",
                        (vend["bank_account"], vend["ifsc"], run_id))
        if rec.get("po_number") and get_po(con, rec["po_number"]):
            add_billing(con, rec["po_number"], rec["total"], run_id, "auto")
    con.commit()
    return run_id


def runs(con):
    out = []
    for r in con.execute("SELECT * FROM runs ORDER BY id DESC"):
        d = dict(r)
        for k in ("reasons", "stages", "extraction", "reason_codes", "review_controls"):
            d[k] = json.loads(d[k]) if d.get(k) else ([] if k in ("reasons", "reason_codes") else None)
        out.append(d)
    return out


def get_run(con, run_id):
    return next((r for r in runs(con) if r["id"] == run_id), None)


def document(con, run_id):
    r = con.execute("SELECT filename, data FROM documents WHERE run_id=?", (run_id,)).fetchone()
    return (r["filename"], bytes(r["data"])) if r else (None, None)


BANK_CONTROL_FIELDS = ("callback_confirmed", "callback_contact", "second_approver", "pay_to")


def review(con, run_id, action, note, po_number=None, reviewer=None, controls=None):
    """Human-in-the-loop: resolve a HOLD as APPROVE or REJECT.
    Returns (ok, message). The system decision stays in `decision`; the human's in
    `final_decision`, with reviewer, time, note, the PO charged and the account to pay.
    Bank-change invoices also need a callback on a known number and a second approver."""
    run = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if not run or run["final_decision"] != "HOLD":
        return False, "Only invoices on HOLD can be reviewed."
    if action not in ("APPROVE", "REJECT"):
        return False, "Action must be APPROVE or REJECT."
    if not (note or "").strip():
        return False, "A reviewer note is required."
    codes = set(json.loads(run["reason_codes"] or "[]"))
    po = po_number or run["po_number"]
    vend = next((v for v in vendors() if v["vendor_id"] == run["vendor_id"]), None)
    pay_to = (vend["bank_account"], vend["ifsc"]) if vend else (None, None)
    controls = dict(controls or {})
    if action == "APPROVE" and codes & {"CREDIT_NOTE", "AMOUNT_INVALID", "CURRENCY_MISMATCH"}:
        return False, ("Credit notes and zero-value documents can't be approved for payment." if
                       codes & {"CREDIT_NOTE", "AMOUNT_INVALID"} else
                       "Foreign-currency invoices can't be approved here: convert and re-key in INR first.")
    if action == "APPROVE" and "BANK_MISMATCH" in codes:
        who = (reviewer or "").strip().lower()
        second = (controls.get("second_approver") or "").strip()
        if not controls.get("callback_confirmed"):
            return False, "Bank details changed: confirm you called the vendor on a number already on file."
        if not (controls.get("callback_contact") or "").strip():
            return False, "Bank details changed: record who confirmed it and the number you dialled."
        if not who:
            return False, "Bank details changed: enter your name as the first approver."
        if not second or second.lower() == who:
            return False, "Bank details changed: a second, different person must approve."
        if controls.get("pay_to") not in ("on_file", "invoice"):
            return False, "Bank details changed: choose which account to pay."
        if controls["pay_to"] == "invoice":
            ext = json.loads(run["extraction"] or "{}")
            pay_to = (ext.get("vendor_bank_account"), ext.get("vendor_ifsc"))
    if action == "APPROVE":
        p = get_po(con, po) if po else None
        if not p:
            return False, "Pick the PO this invoice should be charged to."
        if run["vendor_id"] and p["vendor_id"] != run["vendor_id"]:
            return False, f"{po} belongs to another vendor ({p['vendor_id']})."
        if p["status"] != "open":
            return False, f"{po} is {p['status']}; it can't take more billing."
        if not run["total"] or run["total"] <= 0:
            return False, "Only positive invoice totals can be approved for payment."
        add_billing(con, po, run["total"], run_id, "review")
    con.execute("""UPDATE runs SET final_decision=?, reviewer_note=?, reviewed_at=?, po_number=?, reviewer=?,
                   review_controls=?, pay_to_account=?, pay_to_ifsc=? WHERE id=?""",
                (action, note.strip(), V.now_local().isoformat(timespec="seconds"),
                 po if action == "APPROVE" else run["po_number"], (reviewer or "").strip() or "AP reviewer",
                 json.dumps({k: controls.get(k) for k in BANK_CONTROL_FIELDS}) if controls else None,
                 pay_to[0] if action == "APPROVE" else None, pay_to[1] if action == "APPROVE" else None, run_id))
    con.commit()
    return True, f"Run #{run_id}: HOLD → {action}."


def hold_age_days(started_at, now=None):
    try:
        t = datetime.fromisoformat(started_at)
    except (TypeError, ValueError):
        return None
    return max(0, ((now or V.now_local()) - t) // timedelta(days=1))


def payment_rows(con):
    """Approved invoices as a payment / ERP-upload file: who to pay, how much (net of TDS), which
    account, and who approved it."""
    vend = {v["vendor_id"]: v for v in vendors()}
    out = []
    for r in reversed(runs(con)):
        if r["final_decision"] != "APPROVE" or not r.get("total") or r["total"] <= 0:
            continue
        ctl = r.get("review_controls") or {}
        approved_by = "rules (straight-through)" if not r.get("reviewed_at") else \
            (r.get("reviewer") or "AP reviewer") + (f" + {ctl['second_approver']}" if ctl.get("second_approver") else "")
        tds = r.get("tds_amount") or 0
        master = vend.get(r.get("vendor_id")) or {}
        out.append({
            "run_id": r["id"], "approved_at": r.get("reviewed_at") or r["started_at"], "approved_by": approved_by,
            "vendor_id": r.get("vendor_id"), "vendor_name": r.get("vendor_name"),
            "invoice_number": r.get("invoice_number"), "invoice_date": r.get("invoice_date"),
            "po_number": r.get("po_number"), "gross_amount": round(r["total"], 2),
            "tds_section": r.get("tds_section") or "", "tds_amount": round(tds, 2),
            "net_payable": round(r["net_payable"] if r.get("net_payable") is not None else r["total"] - tds, 2),
            "pay_to_account": r.get("pay_to_account") or master.get("bank_account"),
            "pay_to_ifsc": r.get("pay_to_ifsc") or master.get("ifsc"),
            "bank_change_confirmed_with": ctl.get("callback_contact") or "",
            "msme_pay_by": r.get("pay_by") or "",
        })
    return out
