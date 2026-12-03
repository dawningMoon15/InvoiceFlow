"""Dashboard charts and number formatting.

Altair ships with Streamlit (st.altair_chart), so this adds no dependency. Style rules:
one blue for single-series bars, status colours only where a colour MEANS good / needs a
person / stop (always with a text label), thin rounded bars, hairline grid, every chart
paired with a table view in the UI.
"""
import altair as alt
import pandas as pd

# Palette (light theme, matches .streamlit/config.toml)
SURFACE = "#ffffff"
INK, INK_2, MUTED = "#0b0b0b", "#52514e", "#898781"
GRID, AXIS = "#e1e0d9", "#c3c2b7"
BLUE, BLUE_TRACK = "#2a78d6", "#cde2fb"
GOOD, WARNING, CRITICAL = "#0ca30c", "#fab219", "#d03b3b"
FONT = 'system-ui, -apple-system, "Segoe UI", sans-serif'
DECISION_COLOR = {"Approve": GOOD, "Hold": WARNING, "Reject": CRITICAL}
DECISION_ICON = {"APPROVE": "✅", "HOLD": "🟡", "REJECT": "⛔"}


# --------------------------------------------------------------------------- numbers
def inr_full(x):
    """₹1,18,590 (Indian grouping, no paise)."""
    n = int(round(x or 0))
    s, neg = str(abs(n)), n < 0
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts + [tail])
    return ("-" if neg else "") + "₹" + s


def inr_compact(x):
    """Headline money: ₹59,000 · ₹7.09 L · ₹1.20 Cr."""
    x = x or 0
    if abs(x) >= 1e7:
        return f"₹{x / 1e7:.2f} Cr"
    if abs(x) >= 1e5:
        return f"₹{x / 1e5:.2f} L"
    return inr_full(x)


def pct(x):
    return f"{x:.0%}" if x == x else "-"


# --------------------------------------------------------------------------- styling
def style(chart, height=None):
    c = chart.properties(height=height) if height else chart
    return (c.configure(font=FONT, background="transparent")
            .configure_view(stroke=None)
            .configure_axis(labelColor=INK_2, titleColor=INK_2, labelFontSize=12, titleFontSize=12,
                            titleFontWeight="normal", gridColor=GRID, gridWidth=1, domainColor=AXIS,
                            tickColor=AXIS, labelPadding=6)
            .configure_legend(labelColor=INK_2, labelFontSize=12, symbolType="square", symbolSize=120,
                              orient="bottom", title=None)
            .configure_text(font=FONT))


# --------------------------------------------------------------------------- charts
def decision_mix(runs_df):
    """Tall segmented bars: system decision vs decision after human review."""
    rows = []
    for label, col in (("Rules decided", "decision"), ("After human review", "final_decision")):
        counts = runs_df[col].value_counts()
        total = int(counts.sum())
        x0 = 0.0
        for dec in ("APPROVE", "HOLD", "REJECT"):
            n = int(counts.get(dec, 0))
            if not n:
                continue
            share = n / total
            name = dec.title()
            rows.append({"row": label, "decision": name, "n": n, "share": share, "x0": x0, "x1": x0 + share,
                         "mid": x0 + share / 2,
                         "label": f"{n} {name.lower()}" if share >= 0.14 else (str(n) if share >= 0.06 else ""),
                         "ink": INK if name == "Hold" else "#ffffff"})
            x0 += share
    d = pd.DataFrame(rows)
    y = alt.Y("row:N", sort=["Rules decided", "After human review"], title=None,
              axis=alt.Axis(domain=False, ticks=False, labelFontSize=12, labelColor=INK_2))
    base = alt.Chart(d).encode(y=y)
    bars = base.mark_bar(height=30, cornerRadius=4, stroke=SURFACE, strokeWidth=2).encode(
        x=alt.X("x0:Q", scale=alt.Scale(domain=[0, 1]), axis=None), x2="x1:Q",
        color=alt.Color("decision:N", scale=alt.Scale(domain=list(DECISION_COLOR), range=list(DECISION_COLOR.values())),
                        legend=alt.Legend(title=None)),
        tooltip=[alt.Tooltip("row:N", title="View"), alt.Tooltip("decision:N", title="Decision"),
                 alt.Tooltip("n:Q", title="Invoices"), alt.Tooltip("share:Q", title="Share", format=".0%")])
    text = base.mark_text(fontSize=12, fontWeight=600).encode(
        x="mid:Q", text="label:N", color=alt.Color("ink:N", scale=None))
    return style(bars + text, height=110)


def ranked_bars(df, label_col, value_col, value_text_col, tooltip, color=BLUE, max_label=230):
    """Single-series ranked horizontal bars with the value at the bar end."""
    df = df.sort_values(value_col, ascending=False)
    n = len(df)
    top = float(df[value_col].max() or 1)
    base = alt.Chart(df).encode(
        y=alt.Y(f"{label_col}:N", sort=list(df[label_col]), title=None,
                axis=alt.Axis(domain=False, ticks=False, labelLimit=max_label)),
        x=alt.X(f"{value_col}:Q", title=None, scale=alt.Scale(domain=[0, top * 1.22]),
                axis=alt.Axis(labels=False, ticks=False, domain=False, grid=False)))
    bars = base.mark_bar(height=16, cornerRadiusEnd=4, color=color).encode(tooltip=tooltip)
    text = base.mark_text(align="left", dx=6, fontSize=12, color=INK_2).encode(text=f"{value_text_col}:N")
    return style(bars + text, height=max(60, 30 * n + 10))


def po_meters(pos_df, vendor_names):
    """One meter per PO: billed share of the PO amount. Fill colour = how close to exhausted
    (blue under 80%, amber 80-100%, red over 100%); the text says it too."""
    rows = []
    for _, p in pos_df.iterrows():
        util = p["billed_to_date"] / p["po_amount"] if p["po_amount"] else 0
        state = "over" if util > 1.0005 else ("near" if util >= 0.8 and p["status"] == "open" else "ok")
        rows.append({
            "po": f"{p['po_number']} · {vendor_names.get(p['vendor_id'], p['vendor_id'])}",
            "util": min(util, 1.0), "util_raw": util, "track": 1.0,
            "fill": {"ok": BLUE, "near": WARNING, "over": CRITICAL}[state],
            "text": f"{util:.0%}" + (" · over" if state == "over" else " · closed" if p["status"] != "open" else "")
                    + f"  ({inr_compact(p['billed_to_date'])} of {inr_compact(p['po_amount'])})",
            "billed": inr_full(p["billed_to_date"]), "amount": inr_full(p["po_amount"]),
            "left": inr_full(max(0, p["po_amount"] - p["billed_to_date"])), "status": p["status"]})
    d = pd.DataFrame(rows)
    y = alt.Y("po:N", sort=None, title=None, axis=alt.Axis(domain=False, ticks=False, labelLimit=280))
    tip = [alt.Tooltip("po:N", title="PO"), alt.Tooltip("billed:N", title="Billed"),
           alt.Tooltip("amount:N", title="PO amount"), alt.Tooltip("left:N", title="Remaining"),
           alt.Tooltip("util_raw:Q", title="Used", format=".0%"), alt.Tooltip("status:N", title="Status")]
    x = alt.Scale(domain=[0, 1.75])
    track = alt.Chart(d).mark_bar(height=12, cornerRadius=4, color=BLUE_TRACK).encode(
        y=y, x=alt.X("track:Q", scale=x, axis=None), tooltip=tip)
    fill = alt.Chart(d).mark_bar(height=12, cornerRadius=4).encode(
        y=y, x=alt.X("util:Q", scale=x, axis=None), color=alt.Color("fill:N", scale=None), tooltip=tip)
    text = alt.Chart(d).mark_text(align="left", dx=8, fontSize=12, color=INK_2).encode(
        y=y, x=alt.X("track:Q", scale=x), text="text:N")
    return style(track + fill + text, height=30 * len(d) + 10)
