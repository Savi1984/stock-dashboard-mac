"""Currencies: a watchlist of exchange-rate pairs (e.g. SGD -> LKR) with changes and a chart."""
from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from analytics.fx import COMMON_CURRENCIES, PERIODS, load_rates, summarize, watched_pairs
from app.state import busy, ingestor, start_job
from db.session import session_scope

st.title("Currencies")
st.caption("Exchange rates you follow, as units of the second currency per 1 of the first. Daily closes from "
           "Yahoo, updated with Update all and the daily run. Pairs Yahoo barely covers (like SGD/LKR) are "
           "worked out through USD.")
is_busy = busy()


def fmt_rate(v: float | None) -> str:
    if v is None or pd.isna(v):
        return "–"
    digits = 2 if abs(v) >= 100 else 4 if abs(v) >= 1 else 6
    return f"{v:,.{digits}f}"


# ---------------------------------------------------------------- add pair
with session_scope() as s:
    pairs = watched_pairs(s)

with st.expander("Add currency pair", icon=":material/add:", expanded=not pairs):
    with st.form("add_fx_pair", clear_on_submit=True, border=False):
        c1, c2, c3 = st.columns([2, 2, 1], vertical_alignment="bottom")
        base = c1.selectbox("From", COMMON_CURRENCIES, index=0, accept_new_options=True,
                            help="Pick one or type any 3-letter code")
        quote = c2.selectbox("To", COMMON_CURRENCIES, index=1, accept_new_options=True,
                             help="The rate shows how many of these you get for 1 of the first")
        submitted = c3.form_submit_button("Add", type="primary", disabled=is_busy, width="stretch")
    if is_busy:
        st.caption("Adding is disabled while a job is running.")
    if submitted and base and quote:
        with st.spinner(f"Checking {base.upper()}/{quote.upper()}…"):
            try:
                b, q = ingestor().add_fx_pair(base, quote)
            except ValueError as exc:
                st.error(str(exc))
            else:
                st.success(f"Added {b}/{q}. Loading its history in the background.")
                start_job("fx")
                st.rerun()

if not pairs:
    st.info("No currency pairs yet. Add one above, e.g. SGD to LKR.")
    st.stop()

# ---------------------------------------------------------------- table
rates: dict[tuple[str, str], pd.Series] = {}
rows = []
with session_scope() as s:
    for b, q in pairs:
        rates[(b, q)] = x = load_rates(s, b, q)
        k = summarize(x)
        rows.append({"Pair": f"{b} → {q}", "base": b, "quote": q, "Rate": fmt_rate(k["rate"]),
                     **{p: k.get(p) for p in (*PERIODS, "YTD")},
                     "52w low": fmt_rate(k.get("low_52w")), "52w high": fmt_rate(k.get("high_52w")),
                     "52w position": k.get("pos_52w"), "As of": k["as_of"]})
df = pd.DataFrame(rows)
for col in (*PERIODS, "YTD"):
    df[col] = df[col].astype(float) * 100

pct = lambda label: st.column_config.NumberColumn(label, format="%+.2f%%")  # noqa: E731
event = st.dataframe(
    df, hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row", key="fx_table",
    column_order=["Pair", "Rate", *PERIODS, "YTD", "52w low", "52w high", "52w position", "As of"],
    column_config={
        "Rate": st.column_config.TextColumn("Rate", help="Units of the second currency per 1 of the first"),
        **{p: pct(p) for p in (*PERIODS, "YTD")},
        "52w position": st.column_config.ProgressColumn(
            "52w position", min_value=0.0, max_value=1.0, format="percent",
            help="Where the rate sits between its 52-week low (0%) and high (100%)"),
        "As of": st.column_config.DateColumn(help="Date of the latest daily close"),
    },
)
st.caption("A positive change means the first currency got stronger against the second. "
           "Select a row for its chart.")

c1, _ = st.columns([1, 5])
if c1.button("Update rates", icon=":material/sync:", disabled=is_busy, type="primary"):
    if start_job("fx") is not None:
        st.rerun()

# ---------------------------------------------------------------- selected pair
selected = event.selection.rows if event and event.selection else []
if not selected:
    st.stop()
b, q = df.iloc[selected[0]][["base", "quote"]]
x = rates[(b, q)]

st.subheader(f"{b} → {q}")
c1, c2, c3 = st.columns([3, 2, 1], vertical_alignment="bottom")
span = c1.segmented_control("Range", ["1M", "3M", "6M", "1Y", "5Y", "Max"], default="1Y", key="fx_span")
invert = c2.toggle(f"Show {q} → {b} instead", key="fx_invert")
with c3.popover("Remove", icon=":material/delete:", disabled=is_busy, width="stretch"):
    st.markdown(f"Remove **{b}/{q}** from this page? Stored rates are kept.")
    if st.button("Remove pair", type="primary", key="fx_remove"):
        ingestor().remove_fx_pair(b, q)
        st.rerun()

if x.empty:
    st.info("No rates stored yet. They load in the background after adding; click **Update rates** if not.")
    st.stop()
if invert:
    x, b, q = 1 / x[x > 0], q, b
days = {"1M": 31, "3M": 92, "6M": 183, "1Y": 366, "5Y": 1827}.get(span or "1Y")
y = x[x.index >= x.index.max() - pd.Timedelta(days=days)] if days else x
fig = go.Figure(go.Scatter(x=y.index, y=y.values, line=dict(width=1.6), name=f"{b}/{q}",
                           hovertemplate="%{x|%Y-%m-%d}: %{y:,.6g}<extra></extra>"))
fig.update_layout(height=380, margin=dict(l=10, r=10, t=30, b=10), showlegend=False,
                  title=dict(text=f"{q} per 1 {b}", font=dict(size=13)))
st.plotly_chart(fig, width="stretch")
k = summarize(y)
m1, m2, m3 = st.columns(3)
m1.metric("Latest", fmt_rate(k["rate"]), delta=f"{k['1D'] * 100:+.2f}% today" if k.get("1D") is not None else None)
m2.metric(f"Low ({span or '1Y'})", fmt_rate(float(y.min())))
m3.metric(f"High ({span or '1Y'})", fmt_rate(float(y.max())))
