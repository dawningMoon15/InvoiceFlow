"""Streamlit UI: live run view, dashboard of past runs, PO ledger, how-it-works.

Run locally:  streamlit run app.py
"""
import os
import time

import pandas as pd
import streamlit as st

import config
import db
import extractor
import local_extractor
import pipeline
from pipeline import inr

st.set_page_config(page_title="InvoiceFlow · AP Automation", page_icon="🧾", layout="wide")

BASE = os.path.dirname(os.path.abspath(__file__))
SAMPLES = os.path.join(BASE, "sample_invoices")
ICON = {"pass": "✅", "warn": "⚠️", "hold": "🟡", "reject": "⛔", "skip": "⏭️"}
DEC_STYLE = {"APPROVE": ("#e7f6ec", "#1e7b3a", "✅ APPROVED FOR PAYMENT"),
             "HOLD": ("#fff6e0", "#9a6700", "🟡 ON HOLD: NEEDS HUMAN REVIEW"),
             "REJECT": ("#fdecec", "#b42318", "⛔ REJECTED: DO NOT PAY")}

st.markdown("""<style>
.block-container{padding-top:1.6rem}
.dec{border-radius:10px;padding:14px 18px;margin:6px 0 10px 0;font-weight:700;font-size:1.15rem}
.finding{margin:2px 0 2px 4px;font-size:0.93rem}
.small{color:#667085;font-size:0.82rem}
</style>""", unsafe_allow_html=True)


@st.cache_resource
def get_con():
    return db.connect()


con = get_con()


def secret(name, default=None):
    try:
        return st.secrets.get(name) or os.environ.get(name, default)
    except Exception:
        return os.environ.get(name, default)


# ---------------------------------------------------------------- sidebar
with st.sidebar:
    st.markdown("### 🧾 InvoiceFlow")
    st.caption("Invoice PDF ➜ reasoned payment decision")
    api_key = secret("GEMINI_API_KEY")
    model = secret("GEMINI_MODEL", config.DEFAULT_MODEL)
    mode = st.radio("Extraction engine", ["Built-in reader (PDF text + OCR)", "Gemini AI (needs key)",
                                          "Offline backup"],
                    help="Built-in: free, no API key - reads the PDF text layer, OCR for scans. "
                         "Gemini: AI vision model, better on messy layouts. Offline backup replays "
                         "recorded extractions for the 6 sample invoices only.")
    if mode.startswith("Gemini"):
        if api_key:
            st.success(f"Model: {model}")
        else:
            st.error("GEMINI_API_KEY not set")
    animate = st.toggle("Pace stages for viewing", value=True,
                        help="Adds a short pause between stages so each one is visible on screen.")
    st.divider()
    st.markdown("**Rules in force**")
    st.caption(f"Tolerance: {config.TOLERANCE_PCT:.0%} of PO balance, max {inr(config.TOLERANCE_CAP_INR)}  \n"
               f"Min AI confidence: {config.CONFIDENCE_MIN}  \n"
               f"Required: {', '.join(config.REQUIRED_FIELDS)}")
    st.divider()
    if st.button("↺ Reset demo data", use_container_width=True,
                 help="Clears run history and restores all POs to opening balances."):
        db.reset(con)
        st.session_state.pop("last", None)
        st.toast("Demo data reset")
        st.rerun()


def extract_fn(b, name):
    if mode.startswith("Offline"):
        return extractor.cached_extract(b, name)
    if mode.startswith("Built-in"):
        return local_extractor.extract(b, name)
    return extractor.gemini_extract(b, name, api_key, model)


# ---------------------------------------------------------------- renderers
def render_stage(box, d, idx):
    with box.container(border=True):
        c1, c2 = st.columns([0.8, 0.2])
        c1.markdown(f"**{idx}. {ICON.get(d['status'], '•')} {d['title']}**")
        c2.markdown(f"<div class='small' style='text-align:right'>{d['ms']} ms</div>",
                    unsafe_allow_html=True)
        if d["status"] == "skip":
            st.markdown("<div class='finding small'>Skipped: earlier stage did not provide input.</div>",
                        unsafe_allow_html=True)
        for f in d["findings"]:
            st.markdown(f"<div class='finding'>{ICON[f['level']]} {f['msg']}</div>",
                        unsafe_allow_html=True)
        if d.get("data") and d["key"] != "decision":
            with st.expander("Details"):
                data = d["data"]
                if d["key"] == "extract" and "extraction" in data:
                    show_extraction(data["extraction"])
                    st.caption(f"Engine: {data['meta']}")
                else:
                    st.json(data, expanded=False)


def show_extraction(x):
    if not x:
        return
    conf = x.get("field_confidence") or {}
    rows = []
    for k in ["vendor_name", "vendor_gstin", "invoice_number", "invoice_date", "po_number",
              "subtotal", "tax_amount", "total_amount", "vendor_bank_account"]:
        rows.append({"field": k, "value": "" if x.get(k) is None else str(x.get(k)),
                     "AI confidence": conf.get(k, "")})
    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    if x.get("line_items"):
        st.caption("Line items")
        st.dataframe(pd.DataFrame(x["line_items"]), hide_index=True, use_container_width=True)


def render_decision(rec, final=None):
    dec = final or rec["decision"]
    bg, fg, label = DEC_STYLE[dec]
    st.markdown(f"<div class='dec' style='background:{bg};color:{fg}'>{label}</div>",
                unsafe_allow_html=True)
    c = st.columns(4)
    c[0].metric("Vendor", rec.get("vendor_name") or "-")
    c[1].metric("Invoice #", rec.get("invoice_number") or "-")
    c[2].metric("PO", rec.get("po_number") or "-")
    c[3].metric("Total", inr(rec.get("total")))
    blockers = [r for r in rec["reasons"] if r["level"] in ("hold", "reject")]
    notes = [r for r in rec["reasons"] if r["level"] == "warn"]
    if blockers:
        st.markdown("**Why:**")
        for r in blockers:
            st.markdown(f"- {ICON[r['level']]} *{r['stage']}*: {r['msg']}")
    elif dec == "APPROVE":
        st.markdown("**Why:** every check passed. Vendor verified, no duplicate, PO matched, amount within balance.")
    for r in notes:
        st.markdown(f"- {ICON['warn']} *{r['stage']}*: {r['msg']}")


# ---------------------------------------------------------------- tabs
tab_run, tab_dash, tab_ref, tab_how = st.tabs(
    ["▶️ Process invoice", "📊 Dashboard", "📚 POs & vendors", "ℹ️ How it works"])

with tab_run:
    st.subheader("Process an invoice")
    left, right = st.columns([0.42, 0.58], gap="large")
    with left:
        src = st.radio("Input", ["Upload a file", "Use a sample invoice"], horizontal=True)
        file_bytes, fname = None, None
        if src == "Upload a file":
            up = st.file_uploader("Invoice (PDF or image)", type=["pdf", "png", "jpg", "jpeg"])
            if up:
                file_bytes, fname = up.getvalue(), up.name
        else:
            samples = sorted(f for f in os.listdir(SAMPLES) if f.endswith(".pdf"))
            fname = st.selectbox("Sample", samples)
            with open(os.path.join(SAMPLES, fname), "rb") as f:
                file_bytes = f.read()
            st.download_button("⬇ Download this sample", file_bytes, fname, "application/pdf")
        go = st.button("Run process", type="primary", use_container_width=True,
                       disabled=file_bytes is None)
        st.caption("Suggested demo order: 01 → 02 → 03 → 04 → 05 → 06. Run 01 again to see an "
                   "exact-copy duplicate.")

    with right:
        if go and file_bytes:
            st.markdown(f"**Live run · {fname}**")
            boxes = {k: st.empty() for k, _ in pipeline.STAGES}
            for i, (k, t) in enumerate(pipeline.STAGES, 1):
                boxes[k].markdown(f"<div class='small'>{i}. ○ {t}: waiting</div>", unsafe_allow_html=True)
            order = [k for k, _ in pipeline.STAGES]
            result = None
            for ev in pipeline.run(file_bytes, fname, extract_fn, con):
                if ev["event"] == "start":
                    i = order.index(ev["key"]) + 1
                    boxes[ev["key"]].info(f"{i}. ⏳ {dict(pipeline.STAGES)[ev['key']]}: running…")
                    if animate:
                        time.sleep(0.35)
                elif ev["event"] == "done":
                    d = ev["stage"]
                    render_stage(boxes[d["key"]], d, order.index(d["key"]) + 1)
                else:
                    result = ev["record"]
            st.session_state["last"] = result
            st.divider()
            render_decision(result)
        elif st.session_state.get("last"):
            rec = st.session_state["last"]
            st.markdown(f"**Last run · #{rec['id']} · {rec['filename']}**")
            render_decision(rec)
            st.markdown("**Stage-by-stage trace**")
            for i, d in enumerate(rec["stages"], 1):
                render_stage(st, d, i)
        else:
            st.info("Pick an invoice and press **Run process**. Each stage appears here as it executes.")

with tab_dash:
    runs = db.runs(con)
    st.subheader("Run history")
    if not runs:
        st.info("No runs yet.")
    else:
        df = pd.DataFrame(runs)
        n = len(df)
        fc = df["final_decision"].value_counts()
        c = st.columns(6)
        c[0].metric("Invoices processed", n)
        c[1].metric("Approved", int(fc.get("APPROVE", 0)))
        c[2].metric("On hold", int(fc.get("HOLD", 0)))
        c[3].metric("Rejected", int(fc.get("REJECT", 0)))
        c[4].metric("Straight-through rate", f"{(df['decision'] == 'APPROVE').mean():.0%}",
                    help="Share approved with no human touch")
        blocked = df.loc[df["final_decision"] == "REJECT", "total"].fillna(0).sum()
        c[5].metric("Value stopped (rejected)", inr(blocked))

        st.markdown("##### Review queue")
        queue = df[df["final_decision"] == "HOLD"]
        if queue.empty:
            st.caption("Nothing waiting for review.")
        else:
            st.caption(f"{len(queue)} invoice(s) waiting for a human decision. Open one below to resolve it.")

        flt = st.multiselect("Filter", ["APPROVE", "HOLD", "REJECT"], default=[])
        view = df if not flt else df[df["final_decision"].isin(flt)]
        table = view[["id", "started_at", "filename", "vendor_name", "invoice_number", "po_number",
                      "total", "decision", "final_decision", "duration_ms"]].copy()
        table["total"] = table["total"].apply(inr)
        table["top reason"] = view["reasons"].apply(
            lambda rs: next((r["msg"][:90] for r in rs if r["level"] in ("reject", "hold")), ""))
        table.columns = ["Run", "Time", "File", "Vendor", "Invoice #", "PO", "Total", "System decision",
                         "Final", "ms", "Top reason"]
        st.dataframe(table, hide_index=True, use_container_width=True)

        st.markdown("##### Run detail")
        sel = st.selectbox("Open run", view["id"].tolist(),
                           format_func=lambda i: f"#{i} · " + df.loc[df.id == i, "filename"].iloc[0]
                           + " · " + df.loc[df.id == i, "final_decision"].iloc[0])
        rec = next(r for r in runs if r["id"] == sel)
        render_decision(rec, rec["final_decision"])
        if rec["reviewed_at"]:
            st.info(f"Human review {rec['reviewed_at']}: **{rec['final_decision']}**. "
                    f"Note: {rec['reviewer_note']}")
        if rec["final_decision"] == "HOLD":
            with st.container(border=True):
                st.markdown("**Resolve this hold** (human-in-the-loop)")
                open_pos = [p["po_number"] for p in db.pos(con) if p["status"] == "open"]
                po_opts = ([rec["po_number"]] if rec["po_number"] else []) + \
                          [p for p in open_pos if p != rec["po_number"]]
                po_pick = st.selectbox("Charge to PO", po_opts or ["(none)"], key=f"po{sel}")
                note = st.text_input("Reviewer note (required)", key=f"n{sel}",
                                     placeholder="e.g. Confirmed by phone with vendor's finance contact")
                b1, b2 = st.columns(2)
                if b1.button("Approve for payment", key=f"a{sel}", disabled=not note, type="primary"):
                    db.review(con, sel, "APPROVE", note, None if po_pick == "(none)" else po_pick)
                    st.rerun()
                if b2.button("Reject", key=f"r{sel}", disabled=not note):
                    db.review(con, sel, "REJECT", note)
                    st.rerun()
        st.markdown("**Stage-by-stage trace**")
        for i, d in enumerate(rec["stages"], 1):
            render_stage(st, d, i)

with tab_ref:
    st.subheader("Purchase order register (live balances)")
    pdf = pd.DataFrame(db.pos(con))
    pdf["remaining"] = pdf["po_amount"] - pdf["billed_to_date"]
    pdf["billed %"] = (pdf["billed_to_date"] / pdf["po_amount"]).clip(0, 1.5)
    st.dataframe(pdf, hide_index=True, use_container_width=True, column_config={
        "billed %": st.column_config.ProgressColumn("Billed", min_value=0, max_value=1, format="percent"),
        "po_amount": st.column_config.NumberColumn("PO amount (₹)", format="%.2f"),
        "billed_to_date": st.column_config.NumberColumn("Billed (₹)", format="%.2f"),
        "remaining": st.column_config.NumberColumn("Remaining (₹)", format="%.2f")})
    st.subheader("Approved vendor master")
    st.dataframe(pd.DataFrame(db.vendors()), hide_index=True, use_container_width=True)

with tab_how:
    with open(os.path.join(BASE, "HOW_IT_WORKS.md")) as f:
        st.markdown(f.read())
