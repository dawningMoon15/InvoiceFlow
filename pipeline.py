"""The invoice process: 10 stages, run in order, each producing visible findings.

Design principle: the readers (stage 2) only turn a document into fields with
confidence scores; every decision after that is a plain, deterministic rule from
config.py. Same input -> same decision, and every decision lists its reasons.

Each finding has a level and a stable reason code (config.REASON_CODES):
  pass   - check OK
  warn   - noted, does not block payment
  hold   - needs a human before payment
  reject - must not be paid
Final decision = REJECT if any reject, else HOLD if any hold, else APPROVE.
A stage that throws becomes a HOLD (STAGE_ERROR); the run is still saved.
"""
import difflib
import hashlib
import time
from datetime import timedelta

import config
import db
import validators as V

STAGES = [
    ("ingest", "Receive document"),
    ("extract", "Read the invoice"),
    ("validate", "Completeness & arithmetic"),
    ("vendor", "Vendor & bank verification"),
    ("gst", "GST compliance"),
    ("duplicate", "Duplicate check"),
    ("po_match", "Match to purchase order"),
    ("amount", "Amount vs PO balance"),
    ("payable", "Net payable & due date"),
    ("decision", "Decision"),
]
LEVELS = ["pass", "warn", "hold", "reject"]

norm_id = V.norm_id          # kept for callers of the old names
norm_name = V.norm_name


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


def tolerance(balance):
    return min(config.TOLERANCE_PCT * max(balance, 0), config.TOLERANCE_CAP_INR)


class Stage:
    def __init__(self, key):
        self.key = key
        self.title = dict(STAGES)[key]
        self.findings = []
        self.data = {}
        self.skipped = None

    def add(self, level, code, msg, fields=None):
        assert code in config.REASON_CODES, code
        self.findings.append({"level": level, "code": code, "msg": msg, "fields": fields or []})

    @property
    def status(self):
        if not self.findings:
            return "skip"
        return max((f["level"] for f in self.findings), key=LEVELS.index)

    def to_dict(self, ms):
        return {"key": self.key, "title": self.title, "status": self.status, "skipped": self.skipped,
                "findings": self.findings, "data": self.data, "ms": ms}


def run(file_bytes, filename, extract_fn, con, today=None):
    """Generator. Yields {"event": "start", key} before each stage and
    {"event": "done", stage} after it; finally {"event": "result", record}."""
    today = today or V.today_local()
    file_bytes = file_bytes or b""
    ctx = {"filename": filename, "file_hash": hashlib.sha256(file_bytes).hexdigest()}
    done = []

    def stage(key, fn):
        yield {"event": "start", "key": key}
        t0 = time.time()
        s = Stage(key)
        if ctx.get("stop") and key != "decision":
            s.skipped = ctx["stop"]
        else:
            try:
                fn(s)
            except Exception as e:                      # never crash the run
                s.add("hold", "STAGE_ERROR",
                      f"This check hit an internal error ({type(e).__name__}: {e}). The invoice goes to a "
                      f"human instead of being decided automatically.")
        d = s.to_dict(int((time.time() - t0) * 1000))
        done.append(d)
        yield {"event": "done", "stage": d}

    # 1. INGEST ------------------------------------------------------------
    def ingest(s):
        size_mb = len(file_bytes) / 1024 / 1024
        ext = (filename or "").lower().rsplit(".", 1)[-1] if "." in (filename or "") else ""
        s.data = {"filename": filename, "size_kb": round(len(file_bytes) / 1024, 1),
                  "sha256": ctx["file_hash"][:16] + "..."}
        if not file_bytes:
            s.add("reject", "FILE_EMPTY", "Empty file received - nothing to process.")
        elif size_mb > config.MAX_FILE_MB:
            s.add("reject", "FILE_TOO_LARGE", f"File is {size_mb:.1f} MB; the limit is {config.MAX_FILE_MB} MB. "
                                              f"Ask the vendor for a smaller PDF (an invoice is rarely over 2 MB).")
        elif ext not in config.ALLOWED_EXTENSIONS:
            s.add("reject", "UNSUPPORTED_FILE", f"'.{ext or '?'}' files aren't accepted. Send a PDF, PNG or JPG.")
        else:
            s.add("pass", "FILE_RECEIVED", f"Received {filename} ({s.data['size_kb']} KB); fingerprint recorded.")
            return
        ctx["stop"] = "file was not accepted at intake"
    yield from stage("ingest", ingest)

    # 2. EXTRACT -----------------------------------------------------------
    def extract(s):
        try:
            data, meta = extract_fn(file_bytes, filename)
        except Exception as e:
            ctx["x"] = None
            s.add("hold", "EXTRACTION_FAILED", f"Could not read the invoice automatically: {e} "
                                               f"Route to manual entry.")
            return
        ctx["x"], ctx["meta"] = data, meta
        s.data = {"extraction": data, "meta": meta}
        src = "scan/photo (OCR)" if data.get("is_scanned") else "digital PDF"
        pages = ""
        if (meta.get("page_count") or 1) > 1:
            pages = f"; {meta.get('pages_read')} of {meta.get('page_count')} pages read"
        s.add("pass", "READ_OK", f"Read as {src} using {meta.get('model')} in {meta.get('latency_ms')} ms{pages}.")
        if meta.get("ai_reason"):
            s.add("pass", "ENGINE_INFO", meta["ai_reason"])
        if data.get("extraction_notes"):
            s.add("pass", "ENGINE_INFO", "Reader notes: " + data["extraction_notes"])
        for c in data.get("conflicts") or []:
            label = c["field"].replace("_", " ")
            if c.get("critical"):
                s.add("hold", "ENGINE_CONFLICT", f"The two readers disagree on {label}: built-in read "
                                                 f"'{c['local']}', AI read '{c['ai']}'. A human must check the document.",
                      [c["field"]])
            else:
                s.add("warn", "ENGINE_CONFLICT", f"Readers disagree on {label} ('{c['local']}' vs '{c['ai']}'); "
                                                 f"kept the {c.get('kept', 'higher-confidence')} value.", [c["field"]])
        rq = data.get("read_quality")
        poorly_read = rq is not None and rq < config.READ_QUALITY_MIN
        ctx["poorly_read"] = poorly_read
        if data.get("is_invoice") is False and data.get("total_amount") is None \
                and data.get("invoice_number") in (None, ""):
            if poorly_read:
                s.add("hold", "EXTRACTION_FAILED", f"This scan is too poor to read reliably (OCR quality {rq:.0%}), "
                                                   f"so we can't tell whether it's an invoice. A person should look "
                                                   f"at it or ask for a better copy.")
                ctx["stop"] = "document could not be read reliably"
            else:
                s.add("reject", "NOT_AN_INVOICE", "This document doesn't look like an invoice (no invoice wording, "
                                                  "no invoice number, no total). Nothing to pay; return it to the "
                                                  "sender.")
                ctx["stop"] = "document is not an invoice"
    yield from stage("extract", extract)
    x = ctx.get("x")

    # 3. VALIDATE ----------------------------------------------------------
    def validate(s):
        if x is None:
            return
        conf = x.get("field_confidence") or {}
        conflicted = {c["field"] for c in x.get("conflicts") or [] if c.get("critical")}
        missing = [f for f in config.REQUIRED_FIELDS if x.get(f) in (None, "")]
        for f in missing:
            s.add("hold", "MISSING_FIELD", f"Required field missing: {f.replace('_', ' ')}.", [f])
        if not x.get("invoice_date"):
            s.add("warn", "MISSING_FIELD", "Invoice date not found.", ["invoice_date"])
        low = [f for f in config.CRITICAL_FIELDS
               if x.get(f) not in (None, "") and f not in conflicted and conf.get(f, 0) < config.CONFIDENCE_MIN]
        if low:
            s.add("hold", "LOW_CONFIDENCE", "Reader is unsure about: " +
                  ", ".join(f"{f.replace('_', ' ')} ({conf.get(f, 0):.2f})" for f in low) +
                  f" (needs ≥ {config.CONFIDENCE_MIN}). A human should verify.", low)

        # arithmetic: each line, lines -> subtotal, subtotal + tax -> total
        items = x.get("line_items") or []
        for it in items:
            q, r, a = it.get("quantity"), it.get("unit_price"), it.get("amount")
            if None not in (q, r, a) and abs(q * r - a) > max(config.MATH_SLACK_INR, 0.01 * q):
                s.add("hold", "MATH_MISMATCH", f"Line '{(it.get('description') or '')[:40]}': {q:g} × {inr(r)} = "
                                               f"{inr(q * r)}, but the line says {inr(a)}.", ["line_items"])
        amounts = [i.get("amount") for i in items if i.get("amount") is not None]
        sub, tax, total = x.get("subtotal"), x.get("tax_amount"), x.get("total_amount")
        if amounts and sub is not None and abs(sum(amounts) - sub) > config.MATH_SLACK_INR:
            s.add("hold", "MATH_MISMATCH", f"Line items add up to {inr(sum(amounts))} but the subtotal says "
                                           f"{inr(sub)} (difference {inr(sub - sum(amounts))}).", ["subtotal", "line_items"])
        base = sub if sub is not None else (sum(amounts) if amounts else None)
        if base is not None and tax is not None and total is not None:
            if abs(base + tax - total) > config.MATH_SLACK_INR:
                s.add("hold", "MATH_MISMATCH", f"Subtotal {inr(base)} + tax {inr(tax)} = {inr(base + tax)}, "
                                               f"but the total says {inr(total)}.", ["total_amount", "tax_amount"])
            else:
                s.add("pass", "MATH_OK", f"Arithmetic checks out: {inr(base)} + tax {inr(tax)} = {inr(total)}.")
            if base > 0:
                rate = tax / base
                if not any(abs(rate - r) < 0.005 for r in config.GST_RATES):
                    s.add("warn", "GST_RATE_UNUSUAL", f"Effective tax rate {rate:.1%} is not a standard GST slab.",
                          ["tax_amount"])
        elif total is not None and tax is None:
            s.add("warn", "TAX_NOT_SEPARATE", "Tax not shown separately; treated as included in the total.")

        # dates
        inv_d, due_d = V.to_date(x.get("invoice_date")), V.to_date(x.get("due_date"))
        if inv_d:
            if inv_d > today:
                s.add("warn", "DATE_ANOMALY", f"Invoice is dated in the future ({inv_d.isoformat()}).", ["invoice_date"])
            elif (today - inv_d).days > config.DATE_MAX_AGE_DAYS:
                s.add("warn", "DATE_ANOMALY", f"Invoice is {(today - inv_d).days} days old (over "
                                              f"{config.DATE_MAX_AGE_DAYS}); check it wasn't already paid.", ["invoice_date"])
            if due_d and due_d < inv_d:
                s.add("warn", "DATE_ANOMALY", f"Due date {due_d.isoformat()} is before the invoice date.", ["due_date"])
        # what kind of document / money is this? (only positive INR invoices can be paid)
        cur = x.get("currency") or "INR"
        if x.get("document_type") == "credit_note" or (total is not None and total < 0):
            s.add("hold", "CREDIT_NOTE", f"This is a credit note for {inr(abs(total or 0))}, not a bill: nothing to pay. "
                                         f"AP should offset it against this vendor's open invoices.", ["total_amount"])
            ctx["no_amount_match"] = "credit notes are not matched against PO balances"
        elif total is not None and total == 0:
            s.add("hold", "AMOUNT_INVALID", "The total is zero, so there is nothing to pay. Check the document.",
                  ["total_amount"])
            ctx["no_amount_match"] = "zero-value document"
        if cur != "INR":
            s.add("hold", "CURRENCY_MISMATCH", f"Invoice is in {cur}. POs, tolerances and payments here are in INR, so "
                                               f"it can't be checked against the PO automatically. Convert at the "
                                               f"contracted rate and re-key.", ["total_amount"])
            ctx["no_amount_match"] = f"amounts are in {cur}, POs are in INR"
        if not missing:
            s.add("pass", "FIELDS_OK", "All required fields present.")
        s.data = {"invoice_number": x.get("invoice_number"), "total": total, "currency": cur, "confidence": conf}
    yield from stage("validate", validate)

    # 4. VENDOR ------------------------------------------------------------
    def name_check(s, match, vs):
        """The GSTIN decided who this is; does the printed company name agree?"""
        printed = x.get("vendor_name_printed") or x.get("vendor_name")
        pconf = x.get("vendor_name_printed_conf", (x.get("field_confidence") or {}).get("vendor_name", 0))
        if not printed or ctx.get("poorly_read"):
            return
        p = V.norm_name(printed)

        def sim(name):
            n = V.norm_name(name)
            return 1.0 if p and (p == n or p in n or n in p) else difflib.SequenceMatcher(None, p, n).ratio()
        own = sim(match["vendor_name"])
        other = max(((sim(o["vendor_name"]), o) for o in vs if o["vendor_id"] != match["vendor_id"]),
                    key=lambda t: t[0], default=(0, None))
        if other[1] and other[0] >= config.NAME_MATCH_MIN and other[0] > own:
            s.add("hold", "VENDOR_NAME_MISMATCH", f"Invoice is headed '{printed}', which is another vendor in our master "
                                                  f"({other[1]['vendor_name']}), but its GSTIN belongs to "
                                                  f"{match['vendor_name']}. Possible impersonation: check before paying.",
                  ["vendor_name", "vendor_gstin"])
        elif own < 0.6 and pconf >= config.CONFIDENCE_MIN:
            s.add("warn", "VENDOR_NAME_MISMATCH", f"Invoice is headed '{printed}' but the GSTIN is registered to "
                                                  f"{match['vendor_name']} (trade name vs legal name?).", ["vendor_name"])

    def vendor(s):
        if x is None:
            return
        vs = db.vendors()
        gst = V.norm_id(x.get("vendor_gstin"))
        match, how = next((v for v in vs if gst and V.norm_id(v["gstin"]) == gst), None), "GSTIN"
        if not match and gst and V.gstin_valid(gst):
            match = next((v for v in vs if V.gstin_pan(v["gstin"]) == V.gstin_pan(gst)), None)
            how = "PAN inside the GSTIN"
        if not match:
            scored = sorted(((difflib.SequenceMatcher(None, V.norm_name(x.get("vendor_name")),
                                                      V.norm_name(v["vendor_name"])).ratio(), v) for v in vs),
                            key=lambda t: -t[0])
            if scored and scored[0][0] >= config.NAME_MATCH_MIN:
                match, how = scored[0][1], f"name similarity {scored[0][0]:.0%}"
        if not match:
            name = x.get("vendor_name") or "Unnamed vendor"
            name_conf = (x.get("field_confidence") or {}).get("vendor_name", 0)
            # Reject only when we're sure who it is: a valid (checksummed) GSTIN, a confidently read
            # name, or exact text from a digital PDF. Otherwise it may just be a misread: hold.
            sure = (gst and V.gstin_valid(gst)) or name_conf >= config.CONFIDENCE_MIN or not ctx.get("poorly_read") \
                and not x.get("is_scanned")
            if sure:
                s.add("reject", "VENDOR_UNKNOWN", f"'{name}' is not in the approved vendor master. Unknown suppliers "
                                                  f"aren't paid until onboarded.", ["vendor_name", "vendor_gstin"])
            else:
                s.add("hold", "VENDOR_UNKNOWN", f"Couldn't identify the vendor confidently (read '{name}', confidence "
                                                f"{name_conf:.2f}) - possibly a misread. A person should check the "
                                                f"document before anything is rejected.", ["vendor_name", "vendor_gstin"])
            return
        ctx["vendor"] = match
        s.data = {"vendor_id": match["vendor_id"], "matched_by": how, "master_record": match}
        s.add("pass", "VENDOR_MATCHED", f"Matched {match['vendor_name']} ({match['vendor_id']}) by {how}.")
        if how in ("GSTIN", "PAN inside the GSTIN"):
            name_check(s, match, vs)
        if match["status"] != "approved":
            s.add("reject", "VENDOR_BLOCKED", f"Vendor status is '{match['status']}' - payments not allowed.")
        acct = "".join(c for c in str(x.get("vendor_bank_account") or "") if c.isdigit())
        ifsc = V.norm_id(x.get("vendor_ifsc"))
        if ifsc and not V.ifsc_valid(ifsc):
            s.add("warn", "IFSC_INVALID", f"IFSC '{x.get('vendor_ifsc')}' isn't a valid IFSC format "
                                          f"(4 letters, 0, 6 characters).", ["vendor_ifsc"])
        acct_changed = bool(acct) and acct != V.norm_id(match["bank_account"])
        ifsc_changed = bool(ifsc) and V.ifsc_valid(ifsc) and ifsc != V.norm_id(match["ifsc"])
        if acct_changed or ifsc_changed:
            what = []
            if acct_changed:
                what.append(f"account …{acct[-4:]} vs …{match['bank_account'][-4:]} on file")
            if ifsc_changed:
                what.append(f"IFSC {ifsc} vs {match['ifsc']} on file")
            s.add("hold", "BANK_MISMATCH", "Bank details on the invoice differ from the vendor master (" +
                  "; ".join(what) + "). This is the classic payment-fraud pattern: verify by calling the vendor "
                                    "on a number you already have, never one printed on this invoice.",
                  [f for f, c in (("vendor_bank_account", acct_changed), ("vendor_ifsc", ifsc_changed)) if c])
        elif acct:
            s.add("pass", "BANK_OK", "Bank account and IFSC match the vendor master.")
        else:
            s.add("pass", "BANK_OK", "No bank details printed; payment will go to the account on file.")
    yield from stage("vendor", vendor)
    v = ctx.get("vendor")

    # 5. GST ---------------------------------------------------------------
    def gst(s):
        if x is None or v is None:
            return
        g, master = V.norm_id(x.get("vendor_gstin")), V.norm_id(v["gstin"])
        g_ok = bool(g) and V.gstin_valid(g)
        if not g:
            s.add("warn", "MISSING_FIELD", "Vendor GSTIN not printed on the invoice; input tax credit needs it.",
                  ["vendor_gstin"])
        elif not g_ok:
            s.add("hold", "GSTIN_INVALID", f"GSTIN '{g}' fails the official check-digit test, so it's either "
                                           f"misread or not a real registration.", ["vendor_gstin"])
        elif g == master:
            s.add("pass", "GSTIN_OK", f"GSTIN {g} is valid (check digit) and matches the vendor master.")
        elif V.gstin_pan(g) == V.gstin_pan(master):
            s.add("hold", "GSTIN_MISMATCH", f"GSTIN {g} is a valid registration of the same company (PAN "
                                            f"{V.gstin_pan(g)}) but not the one on file ({master}) - a different "
                                            f"state registration. Confirm which GSTIN should be billed.", ["vendor_gstin"])
        else:
            s.add("hold", "PAN_MISMATCH", f"GSTIN {g} belongs to a different legal entity (PAN {V.gstin_pan(g)}) "
                                          f"than {v['vendor_name']} (PAN {V.gstin_pan(master)}).", ["vendor_gstin"])
        if x.get("tax_amount") is None:
            return
        state = V.gstin_state(g) if g_ok else V.gstin_state(master)
        intra = state == config.BUYER_STATE_CODE
        expected = "CGST+SGST" if intra else "IGST"
        where = (f"vendor in {V.state_name(state)}, we're in {V.state_name(config.BUYER_STATE_CODE)}: "
                 f"{'same' if intra else 'different'} state")
        tt = x.get("tax_type")
        if tt is None:
            s.add("warn", "TAX_TYPE_UNCLEAR", f"Tax isn't labelled IGST or CGST+SGST; expected {expected} ({where}).",
                  ["tax_amount"])
        elif tt != expected:
            s.add("hold", "TAX_TYPE_MISMATCH", f"Invoice charges {tt} but {expected} is required ({where}). Paying "
                                               f"it as-is risks losing the input tax credit; ask for a corrected "
                                               f"invoice.", ["tax_amount"])
        else:
            s.add("pass", "TAX_TYPE_OK", f"{tt} is correct ({where}).")
    yield from stage("gst", gst)

    # 6. DUPLICATE ---------------------------------------------------------
    def duplicate(s):
        if x is None:
            return
        key = V.invoice_key(x.get("invoice_number"))
        ctx["invoice_key"] = key or None
        vid = v["vendor_id"] if v else None
        prior = db.find_prior(con, vid, key or None, ctx["file_hash"])
        if prior:
            p = prior[0]
            if p.get("file_hash") == ctx["file_hash"]:
                s.add("reject", "DUP_FILE", f"Byte-identical file already processed as run #{p['id']} "
                                            f"({p['filename']}, {p['final_decision']}). Paying again would be a "
                                            f"double payment.", ["invoice_number"])
            else:
                s.add("reject", "DUP_INVOICE_KEY", f"Same vendor + invoice number as run #{p['id']} ({p['filename']}, "
                                                   f"{p['final_decision']}), in a different document. Paying again "
                                                   f"would be a double payment.", ["invoice_number"])
            s.data = {"duplicate_of": p, "invoice_key": key}
            return
        near = db.find_near_duplicates(con, vid, x.get("total_amount"), x.get("invoice_date"), key or None,
                                       config.NEAR_DUP_WINDOW_DAYS, config.NEAR_DUP_AMOUNT_SLACK)
        if near:
            n = near[0]
            apart = f", {n['days_apart']} days apart" if n.get("days_apart") is not None else ""
            s.add("hold", "NEAR_DUPLICATE", f"Same vendor and same amount ({inr(n['total'])}) as run #{n['id']} "
                                            f"(invoice '{n['invoice_number'] or 'no number'}'{apart}) but a different "
                                            f"invoice number. Could be the same supply billed twice: confirm it's a "
                                            f"separate delivery.", ["invoice_number", "total_amount"])
            s.data = {"near_duplicates": near, "invoice_key": key}
            return
        s.add("pass", "NO_DUPLICATE", f"No earlier invoice '{x.get('invoice_number')}' from this vendor, and no "
                                      f"same-amount invoice in the last {config.NEAR_DUP_WINDOW_DAYS} days.")
        s.data = {"invoice_key": key}
    yield from stage("duplicate", duplicate)

    # 7. PO MATCH ----------------------------------------------------------
    def po_match(s):
        if x is None or v is None:
            return
        total = x.get("total_amount") or 0
        ref = x.get("po_number")
        if ref:
            po = next((p for p in db.pos(con) if V.norm_id(p["po_number"]) == V.norm_id(ref)), None)
            if not po:
                s.add("hold", "PO_NOT_FOUND", f"PO '{ref}' on the invoice does not exist in the PO register.",
                      ["po_number"])
                return
            if po["vendor_id"] != v["vendor_id"]:
                s.add("hold", "PO_WRONG_VENDOR", f"{po['po_number']} belongs to a different vendor "
                                                 f"({po['vendor_id']}).", ["po_number"])
                return
            if po["status"] != "open":
                s.add("hold", "PO_CLOSED", f"{po['po_number']} is {po['status']} (fully billed).", ["po_number"])
                return
            ctx["po"] = po
            s.add("pass", "PO_MATCHED", f"Invoice cites {po['po_number']} - found, open, belongs to this vendor.")
        elif ctx.get("no_amount_match"):
            s.skipped = ctx["no_amount_match"]
            return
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
                s.add("hold", "PO_MISSING", "No PO reference on the invoice and no open PO for this vendor can "
                                            "cover it.", ["po_number"])
            elif len(cands) == 1 or cands[0][0] < 1 <= cands[1][0]:
                p = cands[0][1]
                ctx["po"] = p
                s.add("hold", "PO_INFERRED", f"No PO reference printed. Best match: {p['po_number']} "
                                             f"({p['description']}) - amount fits. Inferred, so a human must confirm.",
                      ["po_number"])
            else:
                s.add("hold", "PO_AMBIGUOUS", "No PO reference printed and several POs could fit: " +
                      ", ".join(c[1]["po_number"] for c in cands) + ". Human must choose.", ["po_number"])
        if ctx.get("po"):
            s.data["po"] = ctx["po"]
    yield from stage("po_match", po_match)

    # 8. AMOUNT ------------------------------------------------------------
    def amount(s):
        po = ctx.get("po")
        if ctx.get("no_amount_match"):
            s.skipped = ctx["no_amount_match"]
            return
        if x is None or po is None or x.get("total_amount") is None:
            return
        total = x["total_amount"]
        bal = po["po_amount"] - po["billed_to_date"]
        tol = tolerance(bal)
        over = total - bal
        s.data = {"po_amount": po["po_amount"], "billed_before": po["billed_to_date"],
                  "balance": bal, "invoice_total": total, "tolerance": round(tol, 2)}
        if po["billed_to_date"] > 0:
            s.add("pass", "SPLIT_BILLING", f"{po['po_number']} already billed {inr(po['billed_to_date'])} of "
                                           f"{inr(po['po_amount'])} (split invoicing) - balance {inr(bal)}.")
        if over <= config.MATH_SLACK_INR:
            left = bal - total
            msg = f"Invoice {inr(total)} within PO balance {inr(bal)}."
            if left > 1:
                msg += f" Partial billing; {inr(left)} will remain open."
            s.add("pass", "WITHIN_BALANCE", msg)
        elif over <= tol:
            s.add("warn", "WITHIN_TOLERANCE", f"Invoice exceeds balance by {inr(over)} ({over / bal:.1%}) - within "
                                              f"tolerance of {inr(tol)}. Accepted, flagged for record.")
        else:
            s.add("hold", "OVER_PO_BALANCE", f"Invoice {inr(total)} exceeds remaining PO balance {inr(bal)} by "
                                             f"{inr(over)} ({over / max(bal, 1):.0%}). Over-billing - needs approval "
                                             f"or a PO amendment.", ["total_amount"])
    yield from stage("amount", amount)

    # 9. NET PAYABLE & DUE DATE ----------------------------------------------
    def payable(s):
        total = (x or {}).get("total_amount")
        if x is None or v is None or total is None or ctx.get("no_amount_match") or total <= 0:
            if ctx.get("no_amount_match"):
                s.skipped = ctx["no_amount_match"]
            return
        rate = float(v.get("tds_rate") or 0)
        if rate > 0:
            items = [i.get("amount") for i in x.get("line_items") or [] if i.get("amount") is not None]
            base = x.get("subtotal") if x.get("subtotal") is not None else (
                sum(items) if items else total - (x.get("tax_amount") or 0))
            tds = round(rate * base)
            ctx["tds"] = (v.get("tds_section"), tds)
            s.add("pass", "TDS_APPLIED", f"TDS u/s {v.get('tds_section')} @ {rate:.0%} on the taxable value "
                                         f"{inr(base)} (excluding GST) = {inr(tds)}. Net payable to the vendor: "
                                         f"{inr(total - tds)}.")
        if str(v.get("msme", "")).upper() == "Y":
            inv_d = V.to_date(x.get("invoice_date"))
            if inv_d:
                pay_by = inv_d + timedelta(days=config.MSME_PAY_DAYS)
                ctx["pay_by"] = pay_by.isoformat()
                left = (pay_by - today).days
                msg = (f"MSME vendor: must be paid by {pay_by:%d %b %Y} ({config.MSME_PAY_DAYS}-day limit; late "
                       f"payment loses the tax deduction under s.43B(h)). ")
                if left < 0:
                    s.add("warn", "MSME_DUE", msg + f"Overdue by {-left} days.")
                elif left <= 7:
                    s.add("warn", "MSME_DUE", msg + f"Only {left} days left.")
                else:
                    s.add("pass", "MSME_DUE", msg + f"{left} days left.")
        s.data = {"tds": ctx.get("tds"), "pay_by": ctx.get("pay_by")}
    yield from stage("payable", payable)

    # 10. DECISION ---------------------------------------------------------
    all_findings = [f | {"stage": d["title"]} for d in done for f in d["findings"]]
    worst = max((f["level"] for f in all_findings), key=LEVELS.index, default="hold")
    decision = {"reject": "REJECT", "hold": "HOLD"}.get(worst, "APPROVE")
    reasons = [f for f in all_findings if f["level"] in ("hold", "reject")]
    notes = [f for f in all_findings if f["level"] == "warn"]

    def decide(s):
        label = {"APPROVE": "Approved for payment", "HOLD": "On hold - needs human review",
                 "REJECT": "Rejected - do not pay"}[decision]
        s.add({"APPROVE": "pass", "HOLD": "hold", "REJECT": "reject"}[decision], "DECISION", label)
        s.data = {"decision": decision, "reasons": reasons, "notes": notes}
    yield from stage("decision", decide)

    po = ctx.get("po")
    meta = ctx.get("meta") or {}
    rec = {
        "started_at": V.now_local().isoformat(timespec="seconds"),
        # Processing time = time spent inside the stages (excludes UI pacing between them).
        "duration_ms": sum(d["ms"] for d in done),
        "filename": filename, "file_hash": ctx["file_hash"],
        "vendor_id": v["vendor_id"] if v else None,
        "vendor_name": (v or {}).get("vendor_name") or (x or {}).get("vendor_name"),
        "invoice_number": (x or {}).get("invoice_number"),
        "invoice_key": ctx.get("invoice_key"),
        "invoice_date": (x or {}).get("invoice_date"),
        "po_number": po["po_number"] if po else None,
        "total": (x or {}).get("total_amount"),
        "tds_section": (ctx.get("tds") or (None, None))[0], "tds_amount": (ctx.get("tds") or (None, 0))[1] or 0,
        "net_payable": None if ctx.get("no_amount_match") or (x or {}).get("total_amount") is None
        else (x or {})["total_amount"] - ((ctx.get("tds") or (None, 0))[1] or 0),
        "pay_by": ctx.get("pay_by"),
        "decision": decision, "reasons": reasons + notes, "stages": done, "extraction": x,
        "reason_codes": list(dict.fromkeys(f["code"] for f in reasons)),
        "engine": meta.get("model"), "ai_called": bool(meta.get("ai_called")),
    }
    try:
        rec["id"] = db.save_run(con, rec, file_bytes if len(file_bytes) <= config.MAX_FILE_MB * 1024 * 1024 else None)
    except Exception as e:                          # storage failure must not hide the decision
        rec["id"], rec["save_error"] = None, f"{type(e).__name__}: {e}"
    yield {"event": "result", "record": rec}
