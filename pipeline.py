"""The invoice process: 8 stages, run in order, each producing visible findings.

Design principle: the AI reads the document (stage 2); every decision after
that is a plain, deterministic rule from config.py. Same input -> same decision,
and every decision lists the exact reasons behind it.

Each finding has a level:
  pass   - check OK
  warn   - noted, does not block payment
  hold   - needs a human before payment
  reject - must not be paid
Final decision = REJECT if any reject, else HOLD if any hold, else APPROVE.
"""
import difflib
import hashlib
import re
import time
from datetime import datetime

import config
import db

STAGES = [
    ("ingest", "Receive document"),
    ("extract", "AI reads the invoice"),
    ("validate", "Completeness & arithmetic"),
    ("vendor", "Vendor verification"),
    ("duplicate", "Duplicate check"),
    ("po_match", "Match to purchase order"),
    ("amount", "Amount vs PO balance"),
    ("decision", "Decision"),
]
LEVELS = ["pass", "warn", "hold", "reject"]


def inr(x):
    if x is None:
        return "-"
    s = f"{abs(x):,.2f}"
    whole, dec = s.split(".")
    digits = whole.replace(",", "")
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return ("-" if x < 0 else "") + "₹" + whole + "." + dec


def norm_id(s):
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def norm_name(s):
    s = (s or "").lower()
    s = re.sub(r"\b(pvt|private|ltd|limited|llp|inc|co|company|the)\b", " ", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def tolerance(balance):
    return min(config.TOLERANCE_PCT * max(balance, 0), config.TOLERANCE_CAP_INR)


class Stage:
    def __init__(self, key):
        self.key = key
        self.title = dict(STAGES)[key]
        self.findings = []
        self.data = {}

    def add(self, level, msg):
        self.findings.append({"level": level, "msg": msg})

    @property
    def status(self):
        if not self.findings:
            return "skip"
        return max((f["level"] for f in self.findings), key=LEVELS.index)

    def to_dict(self, ms):
        return {"key": self.key, "title": self.title, "status": self.status,
                "findings": self.findings, "data": self.data, "ms": ms}


def run(file_bytes, filename, extract_fn, con):
    """Generator. Yields {"event": "start", key} before each stage and
    {"event": "done", stage} after it; finally {"event": "result", record}."""
    t_start = time.time()
    ctx = {"filename": filename}
    done = []

    def stage(key, fn):
        yield {"event": "start", "key": key}
        t0 = time.time()
        s = Stage(key)
        fn(s)
        d = s.to_dict(int((time.time() - t0) * 1000))
        done.append(d)
        yield {"event": "done", "stage": d}

    # 1. INGEST ------------------------------------------------------------
    def ingest(s):
        ctx["file_hash"] = hashlib.sha256(file_bytes).hexdigest()
        s.data = {"filename": filename, "size_kb": round(len(file_bytes) / 1024, 1),
                  "sha256": ctx["file_hash"][:16] + "..."}
        if not file_bytes:
            s.add("reject", "Empty file received.")
        else:
            s.add("pass", f"Received {filename} ({s.data['size_kb']} KB); fingerprint recorded.")
    yield from stage("ingest", ingest)

    # 2. EXTRACT -----------------------------------------------------------
    def extract(s):
        try:
            data, meta = extract_fn(file_bytes, filename)
            ctx["x"] = data
            s.data = {"extraction": data, "meta": meta}
            src = "scanned image" if data.get("is_scanned") else "digital PDF"
            s.add("pass", f"Read as {src} using {meta.get('model')} in {meta.get('latency_ms')} ms.")
            if data.get("extraction_notes"):
                s.add("pass", "AI note: " + data["extraction_notes"])
        except Exception as e:
            ctx["x"] = None
            s.add("hold", f"Could not read the invoice automatically ({e}). Route to manual entry.")
    yield from stage("extract", extract)
    x = ctx.get("x")

    # 3. VALIDATE ----------------------------------------------------------
    def validate(s):
        if x is None:
            return
        conf = x.get("field_confidence") or {}
        missing = [f for f in config.REQUIRED_FIELDS if x.get(f) in (None, "")]
        for f in missing:
            s.add("hold", f"Required field missing: {f.replace('_', ' ')}.")
        if not x.get("invoice_date"):
            s.add("warn", "Invoice date not found.")
        low = [f"{k} ({v:.2f})" for k, v in conf.items()
               if k in ("vendor_name", "invoice_number", "total_amount")
               and x.get(k) is not None and v < config.CONFIDENCE_MIN]
        if low:
            s.add("hold", "AI is unsure about: " + ", ".join(low) + ". A human should verify.")

        items = x.get("line_items") or []
        amounts = [i.get("amount") for i in items if i.get("amount") is not None]
        sub, tax, total = x.get("subtotal"), x.get("tax_amount"), x.get("total_amount")
        if amounts and sub is not None and abs(sum(amounts) - sub) > config.MATH_SLACK_INR:
            s.add("hold", f"Line items add up to {inr(sum(amounts))} but subtotal says {inr(sub)}.")
        base = sub if sub is not None else (sum(amounts) if amounts else None)
        if base is not None and tax is not None and total is not None:
            if abs(base + tax - total) > config.MATH_SLACK_INR:
                s.add("hold", f"Subtotal {inr(base)} + tax {inr(tax)} ≠ total {inr(total)}.")
            else:
                s.add("pass", f"Arithmetic checks out: {inr(base)} + tax {inr(tax)} = {inr(total)}.")
            if base > 0:
                rate = tax / base
                if not any(abs(rate - r) < 0.005 for r in config.GST_RATES):
                    s.add("warn", f"Effective tax rate {rate:.1%} is not a standard GST slab.")
        elif total is not None:
            s.add("warn", "Tax not shown separately; treated as included in total.")
        if not s.findings or s.status == "pass":
            s.add("pass", "All required fields present.")
        s.data = {"invoice_number": x.get("invoice_number"), "total": total,
                  "confidence": conf}
    yield from stage("validate", validate)

    # 4. VENDOR ------------------------------------------------------------
    def vendor(s):
        if x is None:
            return
        vs = db.vendors()
        gst = norm_id(x.get("vendor_gstin"))
        match = next((v for v in vs if gst and norm_id(v["gstin"]) == gst), None)
        how = "GSTIN"
        if not match:
            scored = sorted(((difflib.SequenceMatcher(None, norm_name(x.get("vendor_name")),
                              norm_name(v["vendor_name"])).ratio(), v) for v in vs),
                            key=lambda t: -t[0])
            if scored and scored[0][0] >= config.NAME_MATCH_MIN:
                match, how = scored[0][1], f"name similarity {scored[0][0]:.0%}"
        if not match:
            s.add("reject", f"'{x.get('vendor_name')}' is not in the approved vendor master.")
            return
        ctx["vendor"] = match
        s.data = {"vendor_id": match["vendor_id"], "matched_by": how, "master_record": match}
        s.add("pass", f"Matched {match['vendor_name']} ({match['vendor_id']}) by {how}.")
        if match["status"] != "approved":
            s.add("reject", f"Vendor status is '{match['status']}' - payments not allowed.")
        if gst and norm_id(match["gstin"]) != gst:
            s.add("hold", f"GSTIN on invoice ({x.get('vendor_gstin')}) differs from master ({match['gstin']}).")
        acct = norm_id(x.get("vendor_bank_account"))
        if acct and acct != norm_id(match["bank_account"]):
            s.add("hold", f"Bank account on invoice (…{acct[-4:]}) does NOT match the account on file "
                          f"(…{match['bank_account'][-4:]}). Classic payment-fraud pattern: verify "
                          f"by calling the vendor on a known number before paying.")
        elif acct:
            s.add("pass", "Bank account matches vendor master.")
    yield from stage("vendor", vendor)
    v = ctx.get("vendor")

    # 5. DUPLICATE ---------------------------------------------------------
    def duplicate(s):
        if x is None:
            return
        key = norm_id(x.get("invoice_number"))
        ctx["invoice_key"] = key
        prior = db.find_prior(con, v["vendor_id"] if v else None, key or None, ctx["file_hash"])
        if prior:
            p = prior[0]
            same_file = "byte-identical file" if p.get("file_hash") == ctx["file_hash"] else "same vendor + invoice number, different document"
            s.add("reject", f"Duplicate of run #{p['id']} ({p['filename']}, {p['final_decision']}) - "
                            f"{same_file}. Paying again would be a double payment.")
            s.data = {"duplicate_of": p}
        else:
            s.add("pass", f"No earlier invoice '{x.get('invoice_number')}' from this vendor.")
    yield from stage("duplicate", duplicate)

    # 6. PO MATCH ----------------------------------------------------------
    def po_match(s):
        if x is None or v is None:
            return
        total = x.get("total_amount") or 0
        ref = x.get("po_number")
        if ref:
            ref_n = norm_id(ref)
            po = next((p for p in db.pos(con) if norm_id(p["po_number"]) == ref_n), None)
            if not po:
                s.add("hold", f"PO '{ref}' on the invoice does not exist in the PO register.")
                return
            if po["vendor_id"] != v["vendor_id"]:
                s.add("hold", f"{po['po_number']} belongs to a different vendor ({po['vendor_id']}).")
                return
            if po["status"] != "open":
                s.add("hold", f"{po['po_number']} is {po['status']} (fully billed).")
                return
            ctx["po"] = po
            s.add("pass", f"Invoice cites {po['po_number']} - found, open, belongs to this vendor.")
        else:
            cands = []
            for p in db.pos(con):
                if p["vendor_id"] == v["vendor_id"] and p["status"] == "open":
                    bal = p["po_amount"] - p["billed_to_date"]
                    if total <= bal + tolerance(bal):
                        cands.append((abs(bal - total), p))
            cands.sort(key=lambda t: t[0])
            s.data = {"candidates": [c[1]["po_number"] for c in cands]}
            if not cands:
                s.add("hold", "No PO reference on invoice and no open PO for this vendor can cover it.")
            elif len(cands) == 1 or cands[0][0] < 1 <= cands[1][0]:
                p = cands[0][1]
                ctx["po"] = p
                ctx["po_inferred"] = True
                s.add("hold", f"No PO reference printed. Best match: {p['po_number']} "
                              f"({p['description']}) - amount fits. Inferred, so a human must confirm.")
            else:
                s.add("hold", "No PO reference printed and several POs could fit: "
                              + ", ".join(c[1]["po_number"] for c in cands) + ". Human must choose.")
        if ctx.get("po"):
            s.data["po"] = ctx["po"]
    yield from stage("po_match", po_match)

    # 7. AMOUNT ------------------------------------------------------------
    def amount(s):
        po = ctx.get("po")
        if x is None or po is None or x.get("total_amount") is None:
            return
        total = x["total_amount"]
        bal = po["po_amount"] - po["billed_to_date"]
        tol = tolerance(bal)
        over = total - bal
        s.data = {"po_amount": po["po_amount"], "billed_before": po["billed_to_date"],
                  "balance": bal, "invoice_total": total, "tolerance": round(tol, 2)}
        if po["billed_to_date"] > 0:
            s.add("pass", f"{po['po_number']} already billed {inr(po['billed_to_date'])} of "
                          f"{inr(po['po_amount'])} (split invoicing) - balance {inr(bal)}.")
        if over <= config.MATH_SLACK_INR:
            left = bal - total
            msg = f"Invoice {inr(total)} within PO balance {inr(bal)}."
            if left > 1:
                msg += f" Partial billing; {inr(left)} will remain open."
            s.add("pass", msg)
        elif over <= tol:
            s.add("warn", f"Invoice exceeds balance by {inr(over)} ({over / bal:.1%}) - within "
                          f"tolerance of {inr(tol)}. Accepted, flagged for record.")
        else:
            s.add("hold", f"Invoice {inr(total)} exceeds remaining PO balance {inr(bal)} by "
                          f"{inr(over)} ({over / max(bal, 1):.0%}). Over-billing - needs approval "
                          f"or a PO amendment.")
    yield from stage("amount", amount)

    # 8. DECISION ----------------------------------------------------------
    all_findings = [f | {"stage": d["title"]} for d in done for f in d["findings"]]
    worst = max((f["level"] for f in all_findings), key=LEVELS.index, default="hold")
    decision = {"reject": "REJECT", "hold": "HOLD"}.get(worst, "APPROVE")
    reasons = [f for f in all_findings if f["level"] in ("hold", "reject")]
    notes = [f for f in all_findings if f["level"] == "warn"]

    def decide(s):
        label = {"APPROVE": "Approved for payment", "HOLD": "On hold - needs human review",
                 "REJECT": "Rejected - do not pay"}[decision]
        s.add({"APPROVE": "pass", "HOLD": "hold", "REJECT": "reject"}[decision], label)
        s.data = {"decision": decision, "reasons": reasons, "notes": notes}
    yield from stage("decision", decide)

    po = ctx.get("po")
    rec = {
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "duration_ms": int((time.time() - t_start) * 1000),
        "filename": filename, "file_hash": ctx["file_hash"],
        "vendor_id": v["vendor_id"] if v else None,
        "vendor_name": (v or {}).get("vendor_name") or (x or {}).get("vendor_name"),
        "invoice_number": (x or {}).get("invoice_number"),
        "invoice_key": ctx.get("invoice_key"),
        "po_number": po["po_number"] if po else None,
        "total": (x or {}).get("total_amount"),
        "decision": decision, "reasons": reasons + notes, "stages": done, "extraction": x,
    }
    rec["id"] = db.save_run(con, rec)
    yield {"event": "result", "record": rec}
