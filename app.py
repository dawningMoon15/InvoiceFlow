"""Streamlit UI for the two real users:
- the AP clerk   -> Process (live run) and Review queue (resolve holds, document side by side)
- the AP manager -> Dashboard (where the manual work comes from, value at risk, PO burn)

Run locally:  streamlit run app.py
"""
import os
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from datetime import datetime

import altair as alt
import pandas as pd
import streamlit as st

import charts
import config
import db
import extractor
import local_extractor
import pipeline
import validators as V

st.set_page_config(page_title="InvoiceFlow · AP Automation", page_icon="🧾", layout="wide")

BASE = os.path.dirname(os.path.abspath(__file__))
SAMPLES = os.path.join(BASE, "sample_invoices")
ICON = {"pass": "✅", "warn": "⚠️", "hold": "🟡", "reject": "⛔", "skip": "⏭️"}
DEC = {"APPROVE": ("#16a34a", "✅ APPROVED FOR PAYMENT"),
       "HOLD": ("#d97706", "🟡 ON HOLD: NEEDS HUMAN REVIEW"),
       "REJECT": ("#dc2626", "⛔ REJECTED: DO NOT PAY")}
PAGES = ["Process", "Review queue", "Dashboard", "Reference data", "How it works"]
PAGE_ICON = {"Process": "▶️", "Review queue": "🗂️", "Dashboard": "📊", "Reference data": "📚",
             "How it works": "ℹ️"}
FIELD_ORDER = ["vendor_name", "vendor_gstin", "invoice_number", "invoice_date", "due_date", "po_number",
               "subtotal", "tax_amount", "total_amount", "vendor_bank_account", "vendor_ifsc"]

st.markdown("""<style>
.block-container{padding-top:3.2rem}
.dec{border-radius:10px;padding:12px 16px;margin:6px 0 10px 0;font-weight:700;font-size:1.1rem;
     border-left:6px solid var(--c);background:color-mix(in srgb, var(--c) 14%, transparent);color:var(--c)}
.finding{margin:2px 0 2px 4px;font-size:0.92rem;line-height:1.35}
.code{font-family:ui-monospace,Menlo,monospace;font-size:.72rem;padding:1px 6px;border-radius:6px;
      background:rgba(127,127,127,.16);margin-right:4px;white-space:nowrap}
.small{opacity:.7;font-size:0.82rem}
.page-title{font-size:1.6rem;font-weight:700;letter-spacing:-.01em;line-height:1.2}
.page-sub{color:#52514e;font-size:.9rem;margin-top:2px}
.tile{background:#fff;border:1px solid #e1e0d9;border-radius:12px;padding:14px 16px 12px;height:100%;
      box-shadow:0 1px 2px rgba(11,11,11,.04)}
.t-label{font-size:.8rem;color:#52514e;display:flex;align-items:center;gap:6px}
.t-dot{width:8px;height:8px;border-radius:50%;display:inline-block}
.t-value{font-size:1.75rem;font-weight:650;color:#0b0b0b;margin-top:4px;line-height:1.15;white-space:nowrap;
         overflow:hidden;text-overflow:ellipsis}
.t-text{font-size:1.05rem;white-space:normal;line-height:1.3;margin-top:8px}
.t-sub{font-size:.78rem;color:#898781;margin-top:4px}
.sec-title{font-size:1.05rem;font-weight:650;color:#0b0b0b}
.sec-cap{font-size:.85rem;color:#52514e;margin:2px 0 8px}
.empty{color:#52514e;padding:14px 0}
[data-testid="stMetricValue"]{font-size:1.2rem;line-height:1.3;white-space:normal;overflow-wrap:anywhere}
[data-testid="stMetricValue"] > div{white-space:normal;overflow:visible;text-overflow:clip}
[data-testid="stVerticalBlockBorderWrapper"]{background:#fff}
</style>""", unsafe_allow_html=True)


@st.cache_resource
def get_con():
    return db.connect()


con = get_con()


@st.cache_resource
def _code_stamp():
    return {"stamp": None}


def _reload_if_code_changed():
    """Streamlit Cloud re-runs app.py after a git push but keeps the previously imported modules in
    memory, so the rules could silently stay old. If any of our modules changed on disk since they
    were loaded, reload them (dependency order), re-run the DB migration and drop cached results."""
    import importlib
    mods = [config, V, db, local_extractor, extractor, pipeline, charts]
    stamp = tuple(os.path.getmtime(m.__file__) for m in mods)
    holder = _code_stamp()
    if holder["stamp"] is not None and holder["stamp"] != stamp:
        for m in mods:
            importlib.reload(m)
        db._init(con)
        st.cache_data.clear()
    holder["stamp"] = stamp


_reload_if_code_changed()
inr = pipeline.inr                        # re-bind in case pipeline was just reloaded
ss = st.session_state
ss.setdefault("page", "Process")         # the current page; the sidebar radio only mirrors it
if "reviewer" in ss:                     # keep the reviewer's name when they leave the queue page
    ss["reviewer"] = ss["reviewer"]


def secret(name, default=None):
    try:
        return st.secrets.get(name) or os.environ.get(name, default)
    except Exception:
        return os.environ.get(name, default)


def goto(page, **state):
    """Navigation callback (runs before the rerun, so it may set widget state)."""
    ss["page"] = page
    for k in [k for k in ss.keys() if str(k).startswith("nav_")]:
        del ss[k]                        # the sidebar radio re-initialises on the new page
    ss.update(state)


def _nav_changed(key):
    ss["page"] = ss[key]


@st.cache_data(ttl=3600, show_spinner="Checking the AI model…")
def model_status(key, model):
    """(model that really answers, ok, message) - cached for an hour."""
    return extractor.resolve_model(key, model)


def inr0(x):
    """Rupees without paise, for headline numbers."""
    return inr(round(x or 0))[:-3]


def code_html(c):
    return f"<span class='code' title='{config.REASON_CODES.get(c, '')}'>{c}</span>"


def ago(ts):
    try:
        secs = (V.now_local() - datetime.fromisoformat(ts)).total_seconds()
    except (TypeError, ValueError):
        return "-"
    if secs < 3600:
        return f"{max(1, int(secs // 60))} min"
    if secs < 86400:
        return f"{int(secs // 3600)} h"
    return f"{int(secs // 86400)} d"


# ---------------------------------------------------------------- sidebar
all_runs = db.runs(con)
open_holds = [r for r in all_runs if r["final_decision"] == "HOLD"]
if ss.get("flash"):
    st.toast(ss.pop("flash"), icon="✅")
api_key = secret("GEMINI_API_KEY")
model = secret("GEMINI_MODEL", config.DEFAULT_MODEL)
ai_ok, ai_msg = None, ""
if api_key:
    resolved, ai_ok, ai_msg = model_status(api_key, model)
    model = resolved or model
no_ai = str(secret("INVOICEFLOW_NO_AI", "")).strip().lower() in ("1", "true", "yes")
ai_available = bool(api_key) and ai_ok is not False and not no_ai
ENGINES = ["Hybrid", "Built-in only", "Gemini only", "Offline backup"]
ENGINE_LABEL = {"Hybrid": "Hybrid: built-in + AI fallback", "Built-in only": "Built-in reader only",
                "Gemini only": "Gemini AI only", "Offline backup": "Offline backup (samples)"}
if "engine" not in ss:
    ss["engine"] = "Hybrid" if api_key else "Built-in only"

with st.sidebar:
    st.markdown("### 🧾 InvoiceFlow")
    st.caption("Invoice PDF ➜ reasoned payment decision")
    # The badge text changes as holds are resolved, and Streamlit treats a changed label as a new widget.
    # So the widget key includes the count and the page lives in ss["page"]: navigation never resets.
    nav_key = f"nav_{len(open_holds)}"
    st.radio("Go to", PAGES, key=nav_key, index=PAGES.index(ss["page"]), label_visibility="collapsed",
             on_change=_nav_changed, args=(nav_key,),
             format_func=lambda p: f"{PAGE_ICON[p]}  {p}" + (f"  ·  {len(open_holds)} waiting"
                                                            if p == "Review queue" and open_holds else ""))
    st.divider()
    st.radio("Extraction engine", ENGINES, key="engine", format_func=ENGINE_LABEL.get,
             help="Hybrid: the free built-in reader runs first; the AI is asked only for scans, missing "
                  "fields or low confidence, and the two readings are cross-checked.\n\n"
                  "Built-in: PDF text layer + OCR, no API key.\n\nGemini only: every page goes to the AI.\n\n"
                  "Offline backup: replays the known-correct reading of the bundled samples (demo safety net).")
    if no_ai:
        st.caption("AI fallback: **off** (disabled for client data)")
    elif not api_key:
        st.caption("AI fallback: **off** (no key)")
        if ss["engine"] in ("Hybrid", "Gemini only"):
            st.warning("No GEMINI_API_KEY set." + (" Hybrid runs the built-in reader only."
                                                   if ss["engine"] == "Hybrid" else " Gemini-only runs will HOLD."))
    elif ss["engine"] in ("Hybrid", "Gemini only"):
        (st.success if ai_ok else st.error if ai_ok is False else st.warning)(ai_msg)
        if not ai_available:
            st.caption("AI fallback: **off** (no working model)")
        else:
            st.caption("Scans are sent to Google Gemini. Free-tier data may be used by Google to improve its "
                       "products: use a paid key or *Built-in reader only* for real client invoices.")
    animate = st.toggle("Pace stages for viewing", value=True,
                        help="Adds a short pause between stages so each one is visible on screen.")
    st.divider()
    with st.popover("↺ Reset demo data", width="stretch"):
        st.markdown("Clears **all runs, reviews and PO billing** for everyone using this link, and restores POs to "
                    "their opening balances.")
        do_reset = st.button("Yes, clear everything", type="primary", width="stretch")
    if do_reset:
        db.reset(con)
        for k in ("last", "review_pick"):
            ss.pop(k, None)
        st.toast("Demo data reset")
        st.rerun()


def extract_fn(b, name):
    eng = ss["engine"]
    ai = (lambda bb, nn: extractor.gemini_extract(bb, nn, api_key, model, timeout=config.AI_TIMEOUT_S)) \
        if ai_available else None
    if eng == "Offline backup":
        return extractor.cached_extract(b, name)
    if eng == "Built-in only":
        x, m = local_extractor.extract(b, name)
        m["ai_reason"] = "Built-in reader only (engine choice): AI not used."
        return x, m
    if eng == "Gemini only":
        return extractor.gemini_extract(b, name, api_key, model)
    return extractor.hybrid_extract(b, name, ai_fn=ai, ai_label=model)


# ---------------------------------------------------------------- renderers
def flagged_fields(rec_or_reasons):
    reasons = rec_or_reasons.get("reasons", []) if isinstance(rec_or_reasons, dict) else rec_or_reasons
    return {f for r in reasons if r["level"] in ("hold", "reject", "warn") for f in r.get("fields", [])}


def field_table(x, flagged=frozenset()):
    if not x:
        return
    conf, src, ev = x.get("field_confidence") or {}, x.get("field_source") or {}, x.get("field_evidence") or {}
    rows = []
    for k in FIELD_ORDER:
        v = x.get(k)
        if k in ("subtotal", "tax_amount", "total_amount") and v is not None:
            v = inr(v)
        rows.append({"": "⚠️" if k in flagged else "", "Field": k.replace("_", " "),
                     "Value": "" if v is None else str(v), "Confidence": float(conf.get(k) or 0),
                     "Source": src.get(k, "-" if x.get(k) is None else ""), "Why": ev.get(k, "")})
    if x.get("tax_type"):
        rows.append({"": "⚠️" if "tax_amount" in flagged else "", "Field": "tax type", "Value": x["tax_type"],
                     "Confidence": float(conf.get("tax_amount") or 0), "Source": src.get("tax_amount", ""),
                     "Why": x.get("tax_description") or ""})
    df = pd.DataFrame(rows)
    sty = df.style.apply(lambda r: ["background-color: rgba(245,158,11,.22)" if r[""] else "" for _ in r], axis=1)
    st.dataframe(sty, hide_index=True, width="stretch", column_config={
        "": st.column_config.TextColumn(width=30),
        "Field": st.column_config.TextColumn(width=125),
        "Value": st.column_config.TextColumn(width=150),
        "Confidence": st.column_config.ProgressColumn(
            "Confidence", min_value=0, max_value=1, format="%.2f", width=95,
            help="Evidence score from the label, the value's format, checksums and OCR quality - a ranking, not a "
                 "probability. Stress-tested on 56 degraded scans: readings at or above 0.75 were right 98% of the "
                 "time, and every wrong one was stopped by a later check (tests/calibration.py)."),
        "Source": st.column_config.TextColumn(width=65),
        "Why": st.column_config.TextColumn("Evidence", width="medium")})
    if x.get("line_items"):
        with st.expander(f"Line items ({len(x['line_items'])})"):
            st.dataframe(pd.DataFrame(x["line_items"]), hide_index=True, width="stretch")


def engine_panel(meta, x):
    eng = " + ".join(meta.get("engines_run") or [meta.get("engine") or meta.get("model", "?")])
    ai = "yes" if meta.get("ai_called") else "no"
    c = st.columns(3)
    c[0].markdown(f"**Engine(s):** {eng}")
    c[1].markdown(f"**AI called:** {ai}")
    pages = f"{meta.get('pages_read')}/{meta.get('page_count')}" if meta.get("page_count") else "-"
    c[2].markdown(f"**Pages read:** {pages}")


def render_stage(box, d, idx):
    with box.container(border=True):
        c1, c2 = st.columns([0.82, 0.18])
        c1.markdown(f"**{idx}. {ICON.get(d['status'], '•')} {d['title']}**")
        c2.markdown(f"<div class='small' style='text-align:right'>{d['ms']} ms</div>", unsafe_allow_html=True)
        if d["status"] == "skip":
            why = d.get("skipped") or "an earlier stage did not provide its input"
            st.markdown(f"<div class='finding small'>Skipped: {why}.</div>", unsafe_allow_html=True)
        for f in d["findings"]:
            st.markdown(f"<div class='finding'>{ICON[f['level']]} {code_html(f.get('code', ''))} {f['msg']}</div>",
                        unsafe_allow_html=True)
        data = d.get("data") or {}
        if d["key"] == "extract" and data.get("extraction"):
            engine_panel(data.get("meta") or {}, data["extraction"])
            field_table(data["extraction"])
        elif data and d["key"] != "decision":
            with st.expander("Details"):
                st.json(data, expanded=False)


def render_decision(rec, final=None):
    dec = final or rec["decision"]
    color, label = DEC[dec]
    st.markdown(f"<div class='dec' style='--c:{color}'>{label}</div>", unsafe_allow_html=True)
    tds = rec.get("tds_amount") or 0
    c = st.columns(5 if tds else 4)
    c[0].metric("Vendor", rec.get("vendor_name") or "-")
    c[1].metric("Invoice #", rec.get("invoice_number") or "-")
    c[2].metric("PO", rec.get("po_number") or "-")
    cur = ((rec.get("extraction") or {}).get("currency") or "INR")
    c[3].metric("Total", inr(rec.get("total")) if cur == "INR" else f"{cur} {rec.get('total') or 0:,.2f}")
    if tds:
        c[4].metric("Net payable", inr(rec.get("net_payable")), help=f"After TDS u/s {rec.get('tds_section')} of {inr(tds)}")
    blockers = [r for r in rec["reasons"] if r["level"] in ("hold", "reject")]
    notes = [r for r in rec["reasons"] if r["level"] == "warn"]
    if blockers:
        st.markdown("**Why:**")
        for r in blockers:
            st.markdown(f"<div class='finding'>{ICON[r['level']]} {code_html(r.get('code', ''))} "
                        f"<i>{r['stage']}</i>: {r['msg']}</div>", unsafe_allow_html=True)
    elif dec == "APPROVE":
        st.markdown("**Why:** every check passed: vendor verified, GST valid, no duplicate, PO matched, "
                    "amount within balance.")
    for r in notes:
        st.markdown(f"<div class='finding'>{ICON['warn']} {code_html(r.get('code', ''))} <i>{r['stage']}</i>: "
                    f"{r['msg']}</div>", unsafe_allow_html=True)
    if rec.get("reviewed_at"):
        st.info(f"Human review by **{rec.get('reviewer') or 'AP reviewer'}** at {rec['reviewed_at']}: "
                f"{rec['decision']} → **{rec['final_decision']}**"
                + (f" (charged to {rec['po_number']})" if rec["final_decision"] == "APPROVE" else "")
                + f". Note: {rec['reviewer_note']}")
        ctl = rec.get("review_controls") or {}
        if ctl.get("second_approver"):
            acct = rec.get("pay_to_account") or ""
            st.success(f"🔒 Bank change approved with controls: callback confirmed with **{ctl.get('callback_contact')}**; "
                       f"second approver **{ctl.get('second_approver')}**; paying "
                       f"{'the account on file' if ctl.get('pay_to') == 'on_file' else 'the new account'} …{acct[-4:]}.")


def trace(rec):
    for i, d in enumerate(rec.get("stages") or [], 1):
        render_stage(st, d, i)


@st.cache_data(max_entries=64, show_spinner=False)
def page_images(run_id, file_hash):
    """Rendered pages (PNG bytes) of the stored document, for the side-by-side review."""
    name, data = db.document(con, run_id)
    if not data:
        return []
    ext = (name or "").lower().rsplit(".", 1)[-1]
    if ext in ("png", "jpg", "jpeg", "webp"):
        return [data]
    out = []
    if shutil.which("pdftoppm"):
        try:
            with tempfile.TemporaryDirectory() as td:
                src = os.path.join(td, "in.pdf")
                with open(src, "wb") as f:
                    f.write(data)
                subprocess.run(["pdftoppm", "-r", "110", "-png", "-f", "1", "-l", str(config.MAX_PAGES), src,
                                os.path.join(td, "pg")], check=True, timeout=60, capture_output=True)
                for p in sorted(os.listdir(td)):
                    if p.startswith("pg"):
                        with open(os.path.join(td, p), "rb") as f:
                            out.append(f.read())
            return out
        except Exception:
            out = []
    try:
        import io

        import pdfplumber
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for p in pdf.pages[:config.MAX_PAGES]:
                buf = io.BytesIO()
                p.to_image(resolution=110).original.save(buf, "PNG")
                out.append(buf.getvalue())
    except Exception:
        pass
    return out


def sample_files():
    files = sorted(f for f in os.listdir(SAMPLES) if f.lower().endswith((".pdf", ".jpg", ".jpeg", ".png")))
    rob = os.path.join(SAMPLES, "robustness")
    if os.path.isdir(rob):
        files += ["robustness/" + f for f in sorted(os.listdir(rob)) if f.lower().endswith(".pdf")]
    return files


# ---------------------------------------------------------------- pages
def page_process():
    page_header("Process an invoice", "Upload an invoice or pick a sample. Each check runs live and explains itself.")
    left, right = st.columns([0.38, 0.62], gap="large")
    with left:
        src = st.radio("Input", ["Use a sample invoice", "Upload a file"], horizontal=True)
        file_bytes, fname = None, None
        if src == "Upload a file":
            up = st.file_uploader("Invoice (PDF, PNG or JPG)", type=config.ALLOWED_EXTENSIONS,
                                  help=f"Up to {config.MAX_FILE_MB} MB. One invoice per file; first "
                                       f"{config.MAX_PAGES} pages are read.")
            st.caption("Demo app: uploaded files are visible to anyone with this link. Don't upload real invoices.")
            if up:
                file_bytes, fname = up.getvalue(), up.name
        else:
            fname = st.selectbox("Sample", sample_files())
            with open(os.path.join(SAMPLES, fname), "rb") as f:
                file_bytes = f.read()
            fname = os.path.basename(fname)
            st.download_button("⬇ Download this sample", file_bytes, fname)
        go = st.button("Run process", type="primary", width="stretch", disabled=file_bytes is None)
        st.caption("Demo order: Reset → 01 → 02 → 03 → 05 → 04 → 06, then review 05 (and 06, with bank-change "
                   "controls) in the queue. More edge cases: 07–14 and the robustness/ files.")
        st.caption(f"Engine: **{ENGINE_LABEL[ss['engine']]}**")

    with right:
        if go and file_bytes:
            st.markdown(f"**Live run · {fname}**")
            order = [k for k, _ in pipeline.STAGES]
            boxes = {k: st.empty() for k in order}
            for i, (k, t) in enumerate(pipeline.STAGES, 1):
                boxes[k].markdown(f"<div class='small'>{i}. ○ {t}: waiting</div>", unsafe_allow_html=True)
            result = None
            for ev in pipeline.run(file_bytes, fname, extract_fn, con):
                if ev["event"] == "start":
                    i = order.index(ev["key"]) + 1
                    boxes[ev["key"]].info(f"{i}. ⏳ {dict(pipeline.STAGES)[ev['key']]}: running…")
                    if animate:
                        time.sleep(0.3)
                elif ev["event"] == "done":
                    d = ev["stage"]
                    render_stage(boxes[d["key"]], d, order.index(d["key"]) + 1)
                else:
                    result = ev["record"]
            ss["last"] = result
            st.divider()
            decision_actions(result)
        elif ss.get("last"):
            rec = db.get_run(con, ss["last"]["id"]) if ss["last"].get("id") else ss["last"]
            rec = rec or ss["last"]
            st.markdown(f"**Last run · #{rec.get('id')} · {rec['filename']}**")
            decision_actions(rec)
            with st.expander("Stage-by-stage trace", expanded=False):
                trace(rec)
        else:
            st.info("Pick an invoice and press **Run process**. Each stage appears here as it executes.")


def decision_actions(rec):
    render_decision(rec, rec.get("final_decision") or rec["decision"])
    if rec.get("save_error"):
        st.error(f"The decision above could not be saved ({rec['save_error']}).")
    if (rec.get("final_decision") or rec["decision"]) == "HOLD" and rec.get("id"):
        st.button("Go to review →", type="primary", on_click=goto, args=("Review queue",),
                  kwargs={"review_pick": rec["id"]})
    elif rec.get("id"):
        st.button("See it on the dashboard →", on_click=goto, args=("Dashboard",))


def page_review():
    page_header("Review queue", "Invoices the rules couldn't approve on their own. Check the document, decide, "
                                "leave a note.")
    holds = sorted(open_holds, key=lambda r: r["id"])            # oldest first
    if not holds:
        st.success("Nothing waiting for review. Invoices the rules can't approve on their own land here.")
        st.button("Process an invoice →", on_click=goto, args=("Process",))
        return
    value = sum(rupee_value(r) for r in holds)
    st.caption(f"**{len(holds)}** invoice(s) waiting · **{inr(value)}** on hold · oldest waiting "
               f"**{ago(holds[0]['started_at'])}**. Oldest first.")
    q = pd.DataFrame([{"Run": r["id"], "Waiting": ago(r["started_at"]), "Vendor": r["vendor_name"] or "?",
                       "Invoice #": r["invoice_number"] or "-", "Total": inr(r["total"]), "Pay by": pay_by_label(r),
                       "Reasons": ", ".join(r["reason_codes"] or [])} for r in holds])
    st.dataframe(q, hide_index=True, width="stretch", height=min(38 * (len(q) + 1) + 4, 260))
    ids = [r["id"] for r in holds]
    if ss.get("review_pick") not in ids:
        ss["review_pick"] = ids[0]
    pick = st.selectbox("Invoice to review", ids, key="review_pick",
                        format_func=lambda i: next(f"#{r['id']} · {r['vendor_name'] or '?'} · "
                                                   f"{r['invoice_number'] or 'no number'} · {inr(r['total'])}"
                                                   for r in holds if r["id"] == i))
    rec = next(r for r in holds if r["id"] == pick)
    x = rec.get("extraction") or {}
    flagged = flagged_fields(rec)
    doc_col, data_col = st.columns([0.47, 0.53], gap="large")
    with doc_col:
        st.markdown(f"**Document · {rec['filename']}**")
        imgs = page_images(rec["id"], rec["file_hash"])
        if imgs:
            for i, im in enumerate(imgs, 1):
                st.image(im, caption=f"Page {i}" if len(imgs) > 1 else None, width="stretch")
        else:
            st.info("No preview available for this document.")
    with data_col:
        st.markdown("**Why it stopped**")
        for r in [r for r in rec["reasons"] if r["level"] in ("hold", "reject")]:
            st.markdown(f"<div class='finding'>{ICON[r['level']]} {code_html(r.get('code', ''))} {r['msg']}</div>",
                        unsafe_allow_html=True)
        for r in [r for r in rec["reasons"] if r["level"] == "warn"]:
            st.markdown(f"<div class='finding small'>{ICON['warn']} {code_html(r.get('code', ''))} {r['msg']}</div>",
                        unsafe_allow_html=True)
        st.markdown("**What was read** (⚠️ = involved in a hold)")
        field_table(x, flagged)
        with st.container(border=True):
            st.markdown("**Decide**")
            pos = [p for p in db.pos(con) if p["status"] == "open"
                   and (not rec["vendor_id"] or p["vendor_id"] == rec["vendor_id"])]
            opts = ([rec["po_number"]] if rec["po_number"] and any(p["po_number"] == rec["po_number"] for p in pos)
                    else []) + [p["po_number"] for p in pos if p["po_number"] != rec["po_number"]]
            bal = {p["po_number"]: p["po_amount"] - p["billed_to_date"] for p in pos}
            po_pick = st.selectbox("Charge to PO (confirm or pick)", opts or ["(no open PO for this vendor)"],
                                   key=f"po{pick}",
                                   format_func=lambda p: f"{p} · balance {inr(bal[p])}" if p in bal else p)
            reviewer = st.text_input("Reviewer", key="reviewer", placeholder="Your name")
            note = st.text_area("Reviewer note (required)", key=f"note{pick}", height=80,
                                placeholder="e.g. Confirmed with Zenith's finance contact on the number on file; "
                                            "PO-2026-1003 is correct.")
            controls, controls_ok = None, True
            codes = set(rec["reason_codes"] or [])
            if "BANK_MISMATCH" in codes:
                master = next((v for v in db.vendors() if v["vendor_id"] == rec["vendor_id"]), {})
                new_acct = str(x.get("vendor_bank_account") or "")
                with st.container(border=True):
                    st.markdown("**🔒 Bank change controls** (required to approve)")
                    st.caption(f"On file: …{str(master.get('bank_account', ''))[-4:]} ({master.get('ifsc', '?')})  ·  "
                               f"On this invoice: …{new_acct[-4:]} ({x.get('vendor_ifsc') or '?'})")
                    called = st.checkbox("I called the vendor on a number already on file, not one printed on this "
                                         "invoice", key=f"cb{pick}")
                    contact = st.text_input("Who confirmed it, and the number dialled", key=f"cc{pick}",
                                            placeholder="e.g. R. Mehta, Zenith finance, +91 11 4000 1234 (from master)")
                    pay_to = st.radio("Pay to", ["on_file", "invoice"], key=f"pt{pick}", horizontal=True,
                                      format_func=lambda o: "Account on file" if o == "on_file"
                                      else "New account on invoice (confirmed)")
                    second = st.text_input("Second approver (a different person)", key=f"sa{pick}")
                controls = {"callback_confirmed": called, "callback_contact": contact, "second_approver": second,
                            "pay_to": pay_to}
                controls_ok = called and contact.strip() and second.strip() and reviewer.strip() \
                    and second.strip().lower() != reviewer.strip().lower()
            blocked = codes & {"CREDIT_NOTE", "AMOUNT_INVALID", "CURRENCY_MISMATCH"}
            b1, b2 = st.columns(2)
            ready = bool(note.strip())
            if b1.button("Approve for payment", key=f"a{pick}", type="primary",
                         disabled=not ready or not opts or not controls_ok or bool(blocked), width="stretch"):
                ok, msg = db.review(con, pick, "APPROVE", note, po_pick if opts else None, reviewer, controls)
                (st.toast if ok else st.error)(msg)
                if ok:
                    st.rerun()
            if b2.button("Reject", key=f"r{pick}", disabled=not ready, width="stretch"):
                ok, msg = db.review(con, pick, "REJECT", note, None, reviewer)
                (st.toast if ok else st.error)(msg)
                if ok:
                    st.rerun()
            if blocked:
                st.caption("Credit notes, zero-value and foreign-currency documents can't be approved for payment "
                           "here. Reject (with a note) or leave on hold for offset / re-keying.")
            elif not ready:
                st.caption("Write a note to enable the buttons; it's stored with your name and the time.")
            elif not controls_ok:
                st.caption("Complete the bank change controls: callback, contact, and a second, different approver.")
        with st.expander("Full stage-by-stage trace"):
            trace(rec)


BATCH = ["01_happy_acme.pdf", "02_split_part1_brightpath.pdf", "03_split_part2_brightpath.pdf",
         "05_scanned_zenith_no_po.pdf", "04_duplicate_acme_resend.pdf", "06_bank_change_zenith.pdf",
         "07_missing_invoice_no.pdf", "08_lines_dont_add_up.pdf", "09_grand_total_no_decimals.pdf",
         "10_near_duplicate_sunrise.pdf", "11_photo_coastal.jpg", "12_credit_note_sunrise.pdf",
         "13_usd_zenith.pdf", "14_name_gstin_mismatch.pdf"]


def run_batch():
    """Process the bundled sample inbox in demo order with the selected engine."""
    tally = Counter()
    with st.status(f"Processing the sample inbox ({len(BATCH)} invoices)…", expanded=True) as box:
        for name in BATCH:
            path = os.path.join(SAMPLES, name)
            if not os.path.exists(path):
                continue
            with open(path, "rb") as f:
                data = f.read()
            rec = [ev for ev in pipeline.run(data, name, extract_fn, con)][-1]["record"]
            tally[rec["decision"]] += 1
            box.write(f"{charts.DECISION_ICON[rec['decision']]} **{name}** → {rec['decision']}"
                      + (f" · {', '.join(rec['reason_codes'])}" if rec["reason_codes"] else ""))
        box.update(label="Sample inbox processed", state="complete")
    ss["flash"] = (f"Processed {sum(tally.values())} invoices: {tally['APPROVE']} approved, "
                   f"{tally['HOLD']} on hold, {tally['REJECT']} rejected.")
    st.rerun()


NOT_PAYABLE = {"CREDIT_NOTE", "AMOUNT_INVALID", "CURRENCY_MISMATCH"}


def rupee_value(r):
    """The run's amount in rupees for money totals: 0 for credit notes, zero bills and foreign currency
    (they're not rupee payables, so they mustn't inflate '₹ on hold' or '₹ approved')."""
    if set(r.get("reason_codes") or []) & NOT_PAYABLE or (r.get("total") or 0) <= 0:
        return 0.0
    return float(r["total"])


def pay_by_label(r):
    """MSME pay-by date with a warning when it's close or past."""
    d = V.to_date(r.get("pay_by"))
    if not d:
        return "—"
    left = (d - V.today_local()).days
    return f"{'⚠️ ' if left <= 7 else ''}{d:%d %b}" + (f" ({left} d)" if left >= 0 else f" (overdue {-left} d)")


def tile(label, value, sub="", tone=None):
    dot = f"<span class='t-dot' style='background:{tone}'></span>" if tone else ""
    cls = "t-value" if len(str(value)) <= 12 else "t-value t-text"     # words, not numbers: smaller, may wrap
    return (f"<div class='tile'><div class='t-label'>{dot}{label}</div><div class='{cls}'>{value}</div>"
            f"<div class='t-sub'>{sub}</div></div>")


def tiles(items):
    for col, item in zip(st.columns(len(items)), items):
        col.markdown(tile(*item), unsafe_allow_html=True)


def page_header(title, sub):
    st.markdown(f"<div class='page-title'>{title}</div><div class='page-sub'>{sub}</div>", unsafe_allow_html=True)
    st.write("")


def section(title, caption=None):
    st.markdown(f"<div class='sec-title'>{title}</div>" +
                (f"<div class='sec-cap'>{caption}</div>" if caption else ""), unsafe_allow_html=True)


def page_dashboard():
    head, actions = st.columns([0.62, 0.38], vertical_alignment="bottom")
    with head:
        st.markdown("<div class='page-title'>Accounts payable overview</div>", unsafe_allow_html=True)
    if not all_runs:
        with head:
            st.markdown("<div class='page-sub'>No invoices processed yet.</div>", unsafe_allow_html=True)
        with st.container(border=True):
            section("Nothing to show yet",
                    f"Run the bundled sample inbox to fill this page: {len(BATCH)} documents across three layouts, "
                    "a scan, a phone photo, a credit note and a USD invoice, covering the happy path and every edge "
                    "case. It takes a few seconds.")
            c1, c2, _ = st.columns([0.32, 0.25, 0.43])
            if c1.button(f"Process the sample inbox ({len(BATCH)})", type="primary", width="stretch"):
                run_batch()
            c2.button("Process one invoice", on_click=goto, args=("Process",), width="stretch")
        return

    df = pd.DataFrame(all_runs)
    n = len(df)
    df["total_inr"] = [rupee_value(r) for r in all_runs]
    total = df["total_inr"]
    started = pd.to_datetime(df["started_at"], errors="coerce")
    fin = df["final_decision"].value_counts()
    sysd = df["decision"].value_counts()
    held_value = total[df["final_decision"] == "HOLD"].sum()
    secs = df["duration_ms"].fillna(0) / 1000
    ai_n = int(df["ai_called"].fillna(0).astype(bool).sum())
    with head:
        st.markdown(f"<div class='page-sub'>{n} invoices · {started.min():%d %b %H:%M} – {started.max():%d %b %H:%M}"
                    f" · reader: {ENGINE_LABEL[ss['engine']]}</div>", unsafe_allow_html=True)
    with actions:
        a1, a2, a3 = st.columns(3)
        a1.button(f"Work the queue ({len(open_holds)})", type="primary", width="stretch",
                  on_click=goto, args=("Review queue",), disabled=not open_holds)
        pay = pd.DataFrame(db.payment_rows(con))
        a2.download_button("⬇ Payment file", pay.to_csv(index=False).encode() if not pay.empty else b"",
                           f"payment_file_{V.today_local():%Y%m%d}.csv", "text/csv", width="stretch",
                           disabled=pay.empty,
                           help="Approved invoices as a bank-upload / ERP file (mock): net of TDS, the account to pay, "
                                "who approved, MSME pay-by date.")
        if a3.button("Sample inbox", width="stretch",
                     help=f"Runs the {len(BATCH)} bundled invoices again (duplicates will now be caught)."):
            run_batch()

    tiles([("Invoices processed", f"{n}",
            f"{fin.get('APPROVE', 0)} approved · {fin.get('HOLD', 0)} on hold · {fin.get('REJECT', 0)} rejected"),
           ("Straight-through rate", charts.pct(sysd.get("APPROVE", 0) / n),
            f"{sysd.get('APPROVE', 0)} of {n} with no human touch", charts.GOOD),
           ("Value approved", charts.inr_compact(total[df["final_decision"] == "APPROVE"].sum()),
            f"{charts.inr_compact(held_value)} waiting on review"),
           ("Value stopped", charts.inr_compact(total[df["final_decision"] == "REJECT"].sum()),
            f"{fin.get('REJECT', 0)} invoice(s) rejected, not paid", charts.CRITICAL)])
    st.write("")
    tiles([("Hold rate", charts.pct(sysd.get("HOLD", 0) / n), f"{sysd.get('HOLD', 0)} sent to a person", charts.WARNING),
           ("Reject rate", charts.pct(sysd.get("REJECT", 0) / n), f"{sysd.get('REJECT', 0)} stopped by the rules",
            charts.CRITICAL),
           ("AI fallback rate", charts.pct(ai_n / n),
            f"AI read {ai_n} of {n}" if api_key or ai_n else "AI fallback off (no key)"),
           ("Clerk time saved (est.)",
            f"{(sysd.get('APPROVE', 0) + sysd.get('REJECT', 0)) * config.MANUAL_MINUTES_PER_INVOICE / 60:.1f} h",
            f"{sysd.get('APPROVE', 0) + sysd.get('REJECT', 0)} decided by rules × {config.MANUAL_MINUTES_PER_INVOICE} "
            f"min by hand (assumed) · avg run {secs.mean():.1f} s")])

    st.write("")
    with st.container(border=True):
        section("Decisions", "What the rules settled on their own, and where invoices ended up after review.")
        st.altair_chart(charts.decision_mix(df), theme=None, width="stretch")
        with st.expander("Table view"):
            st.dataframe(pd.DataFrame({"Decision": ["APPROVE", "HOLD", "REJECT"],
                                       "Rules decided": [int(sysd.get(k, 0)) for k in ("APPROVE", "HOLD", "REJECT")],
                                       "After review": [int(fin.get(k, 0)) for k in ("APPROVE", "HOLD", "REJECT")]}),
                         hide_index=True, width="stretch")

    ex = [{"code": c, "value": rupee_value(r)} for r in all_runs for c in (r["reason_codes"] or [])]
    with st.container(border=True):
        if not ex:
            section("Where the manual work comes from", "No exceptions yet: every invoice went straight through.")
        else:
            e = pd.DataFrame(ex).groupby("code").agg(invoices=("code", "size"), value=("value", "sum")).reset_index()
            e["reason"] = e["code"].map(lambda c: config.REASON_CODES.get(c, c))
            e = e.sort_values(["invoices", "value"], ascending=False).reset_index(drop=True)
            e["share"] = e["invoices"] / e["invoices"].sum()
            e["cumulative"] = e["share"].cumsum()
            e["n_txt"] = e["invoices"].astype(str)
            e["v_txt"] = e["value"].map(charts.inr_compact)
            top = e.iloc[0]
            section("Where the manual work comes from",
                    f"Each bar is a rule that stopped invoices. Top: <b>{top['reason']}</b> "
                    f"({top['invoices']} of {int(e['invoices'].sum())} exceptions, {charts.inr_compact(top['value'])}).")
            tip = [alt.Tooltip("reason:N", title="Reason"), alt.Tooltip("code:N", title="Code"),
                   alt.Tooltip("invoices:Q", title="Invoices"), alt.Tooltip("v_txt:N", title="Value"),
                   alt.Tooltip("share:Q", title="Share of exceptions", format=".0%")]
            c1, c2 = st.columns(2, gap="large")
            with c1:
                st.caption("Invoices stopped")
                st.altair_chart(charts.ranked_bars(e, "reason", "invoices", "n_txt", tip), theme=None, width="stretch")
            with c2:
                st.caption("Value stopped (₹)")
                st.altair_chart(charts.ranked_bars(e, "reason", "value", "v_txt", tip), theme=None, width="stretch")
            with st.expander("Table view"):
                st.dataframe(e[["code", "reason", "invoices", "v_txt", "share", "cumulative"]].rename(
                    columns={"v_txt": "value"}), hide_index=True, width="stretch", column_config={
                    "share": st.column_config.ProgressColumn("Share", min_value=0, max_value=1, format="percent"),
                    "cumulative": st.column_config.ProgressColumn("Cumulative", min_value=0, max_value=1,
                                                                  format="percent")})

    with st.container(border=True):
        section("Open holds", "Invoices waiting for a person, oldest first.")
        if not open_holds:
            st.markdown("<div class='empty'>✅ Queue is clear.</div>", unsafe_allow_html=True)
        else:
            oldest = min(open_holds, key=lambda r: r["id"])
            soon = [r for r in open_holds if r.get("pay_by") and
                    (V.to_date(r["pay_by"]) - V.today_local()).days <= 7]
            tiles([("Waiting", f"{len(open_holds)}", "invoices", charts.WARNING),
                   ("On hold", charts.inr_compact(held_value), "not yet paid"),
                   ("Oldest", ago(oldest["started_at"]), f"run #{oldest['id']}"),
                   ("MSME due ≤ 7 days", f"{len(soon)}", "legal 45-day limit", charts.CRITICAL if soon else None)])
            st.write("")
            h = pd.DataFrame([{"Run": r["id"], "Waiting": ago(r["started_at"]), "Vendor": r["vendor_name"] or "?",
                               "Total": charts.inr_full(r["total"]), "Pay by": pay_by_label(r),
                               "Why": ", ".join(config.REASON_CODES.get(c, c) for c in (r["reason_codes"] or []))}
                              for r in sorted(open_holds, key=lambda r: r["id"])])
            st.dataframe(h, hide_index=True, width="stretch", column_config={
                "Run": st.column_config.NumberColumn(width=50), "Waiting": st.column_config.TextColumn(width=70),
                "Total": st.column_config.TextColumn(width=100), "Why": st.column_config.TextColumn(width="large")})
            st.button("Open the review queue →", on_click=goto, args=("Review queue",), key="dash_queue")
    with st.container(border=True):
        section("Vendors", "Who sends the invoices, and whose invoices need a person.")
        rows = []
        for vname, g in df.groupby(df["vendor_name"].fillna("(unknown vendor)")):
            codes = Counter(c for rc in g["reason_codes"] for c in (rc or []))
            rows.append({"Vendor": vname, "Invoices": len(g), "Value": charts.inr_full(g["total_inr"].sum()),
                         "Straight-through": round(100 * (g["decision"] == "APPROVE").mean()),
                         "Top reason": config.REASON_CODES.get(codes.most_common(1)[0][0], "") if codes else "—"})
        st.dataframe(pd.DataFrame(rows).sort_values("Invoices", ascending=False), hide_index=True, width="stretch",
                     column_config={"Straight-through": st.column_config.ProgressColumn(
                         "Straight-through", min_value=0, max_value=100, format="%d%%")})

    with st.container(border=True):
        p = pd.DataFrame(db.pos(con))
        vnames = {v["vendor_id"]: v["vendor_name"].replace(" Pvt Ltd", "").replace(" LLP", "") for v in db.vendors()}
        used = p["billed_to_date"] / p["po_amount"]
        near = int(((used >= 0.8) & (used <= 1.0005) & (p["status"] == "open")).sum())
        over = int((used > 1.0005).sum())
        flags = ([f"{near} open PO{'s are' if near != 1 else ' is'} 80%+ used (amber)"] if near else []) + \
                ([f"{over} billed slightly over the PO amount, within tolerance (red)"] if over else [])
        section("Purchase order burn", "How much of each PO has been billed. " +
                (" and ".join(flags) + ": the next invoice against them will likely hold." if flags
                 else "No PO is close to its limit."))
        st.altair_chart(charts.po_meters(p, vnames), theme=None, width="stretch")
        with st.expander("Table view"):
            st.dataframe(pd.DataFrame({
                "PO": p["po_number"], "Vendor": p["vendor_id"].map(vnames), "Description": p["description"],
                "PO amount": p["po_amount"].map(charts.inr_full), "Billed": p["billed_to_date"].map(charts.inr_full),
                "Remaining": (p["po_amount"] - p["billed_to_date"]).clip(lower=0).map(charts.inr_full),
                "Used": (100 * p["billed_to_date"] / p["po_amount"]).round(), "Status": p["status"]}),
                hide_index=True, width="stretch",
                column_config={"Used": st.column_config.ProgressColumn("Used", min_value=0, max_value=100, format="%d%%")})

    with st.container(border=True):
        section("Run history", "Every invoice processed. Click a row to open its full stage-by-stage trace.")
        f1, f2, f3 = st.columns(3)
        dec_f = f1.multiselect("Final decision", ["APPROVE", "HOLD", "REJECT"], placeholder="All decisions")
        ven_f = f2.multiselect("Vendor", sorted(df["vendor_name"].dropna().unique()), placeholder="All vendors")
        code_f = f3.multiselect("Reason", sorted({c for rc in df["reason_codes"] for c in (rc or [])}),
                                format_func=lambda c: config.REASON_CODES.get(c, c), placeholder="All reasons")
        view = df
        if dec_f:
            view = view[view["final_decision"].isin(dec_f)]
        if ven_f:
            view = view[view["vendor_name"].isin(ven_f)]
        if code_f:
            view = view[view["reason_codes"].apply(lambda rc: bool(set(rc or []) & set(code_f)))]
        if view.empty:
            st.caption("No runs match these filters.")
            return
        table = pd.DataFrame({
            "Run": view["id"], "When": pd.to_datetime(view["started_at"]).dt.strftime("%d %b %H:%M"),
            "Status": view["final_decision"].map(lambda d: f"{charts.DECISION_ICON.get(d, '')} {d}"),
            "Rules said": view["decision"],
            "Vendor": view["vendor_name"].fillna("?"), "Invoice #": view["invoice_number"].fillna("—"),
            "Total": view["total"].map(lambda t: charts.inr_full(t) if t == t and t is not None else "—"),
            "Reasons": view["reason_codes"].apply(lambda rc: ", ".join(rc or []) or "—"),
            "AI": view["ai_called"].fillna(0).astype(bool),
            "File": view["filename"]})
        sel = st.dataframe(table, hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row",
                           key="hist", column_config={"Run": st.column_config.NumberColumn(width=50),
                                                     "AI": st.column_config.CheckboxColumn(width=40)})
        rows = sel.selection.rows if sel and sel.selection else []
        if rows:
            rec = next(r for r in all_runs if r["id"] == int(table.iloc[rows[0]]["Run"]))
            st.divider()
            st.markdown(f"**Run #{rec['id']} · {rec['filename']}**")
            render_decision(rec, rec["final_decision"])
            if rec["final_decision"] == "HOLD":
                st.button("Review this invoice →", type="primary", on_click=goto, args=("Review queue",),
                          kwargs={"review_pick": rec["id"]})
            with st.expander("Stage-by-stage trace", expanded=True):
                trace(rec)


def page_reference():
    page_header("Reference data", "CSV files stand in for the ERP. PO balances are live: every approval is added "
                                  "to the PO it's charged to.")
    p = pd.DataFrame(db.pos(con))
    p["remaining"] = p["po_amount"] - p["billed_to_date"]
    p["utilisation"] = (p["billed_to_date"] / p["po_amount"]).clip(0, 1.5)
    st.markdown("##### Purchase order register")
    st.dataframe(p.assign(po_amount=p["po_amount"].map(inr), billed_to_date=p["billed_to_date"].map(inr),
                          remaining=p["remaining"].map(inr)),
                 hide_index=True, width="stretch", column_config={
                     "utilisation": st.column_config.ProgressColumn("Billed", min_value=0, max_value=1,
                                                                    format="percent")})
    st.markdown("##### Approved vendor master")
    st.dataframe(pd.DataFrame(db.vendors()), hide_index=True, width="stretch")
    st.markdown("##### Rules in force")
    st.dataframe(pd.DataFrame([
        ("Amount tolerance", f"{config.TOLERANCE_PCT:.0%} of remaining PO balance, max {inr(config.TOLERANCE_CAP_INR)}"),
        ("Minimum reading confidence", f"{config.CONFIDENCE_MIN} on {', '.join(config.CRITICAL_FIELDS)}"),
        ("Required fields", ", ".join(config.REQUIRED_FIELDS)),
        ("Reader conflict → HOLD on", ", ".join(config.CONFLICT_FIELDS)),
        ("Near-duplicate", f"same vendor, same amount (±{inr(config.NEAR_DUP_AMOUNT_SLACK)}), "
                           f"within {config.NEAR_DUP_WINDOW_DAYS} days"),
        ("Stale invoice warning", f"older than {config.DATE_MAX_AGE_DAYS} days"),
        ("Buyer GSTIN / state", f"{config.BUYER_GSTIN} / {config.BUYER_STATE_CODE}"),
        ("File limits", f"{config.MAX_FILE_MB} MB, first {config.MAX_PAGES} pages, "
                        f"{', '.join(config.ALLOWED_EXTENSIONS)}"),
    ], columns=["Rule", "Setting"]), hide_index=True, width="stretch")
    st.markdown("##### Reason codes")
    st.dataframe(pd.DataFrame(sorted(config.REASON_CODES.items()), columns=["Code", "Meaning"]),
                 hide_index=True, width="stretch")


def page_how():
    with open(os.path.join(BASE, "HOW_IT_WORKS.md")) as f:
        st.markdown(f.read())


{"Process": page_process, "Review queue": page_review, "Dashboard": page_dashboard,
 "Reference data": page_reference, "How it works": page_how}[ss["page"]]()
