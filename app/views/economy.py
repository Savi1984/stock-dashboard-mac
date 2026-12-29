"""Economy: US cycle phase and consumer health from FRED data (v2 FR-81..FR-83)."""
from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from analytics.industries import (
    CONSUMER_SERIES,
    FRED_SERIES,
    PHASE_HELP,
    consumer_health_from,
    economy_phase_from,
    load_all_macro,
)
from app.state import busy, start_job
from db.session import session_scope

PHASE_ICON = {"Early": "🌱 Early", "Mid": "☀️ Mid", "Late": "🍂 Late", "Downturn": "❄️ Downturn", "Mixed": "⚖️ Mixed"}
HEALTH_ICON = {"Strong": "💪 Strong", "Okay": "👌 Okay", "Weak": "⚠️ Weak"}
SERIES = {**FRED_SERIES, **CONSUMER_SERIES}
YOY = {"INDPRO", "RSAFS", "PCE", "REVOLSL"}  # levels shown as growth rates

st.title("Economy")
st.caption("US economic data from FRED (St. Louis Fed): the business-cycle phase and consumer health, which also feed "
           "the sector phases. Public statistics, revised over time; card-spending data from card networks is paid and "
           "not used. Applies to all markets as a background signal.")

c1, c2 = st.columns([1.3, 5], vertical_alignment="center")
if c1.button("Refresh data", disabled=busy(), icon=":material/refresh:",
             help="Runs Rebuild industries: FRED data, then industry statistics"):
    if start_job("industries") is not None:
        st.rerun()

with session_scope() as s:
    macro = load_all_macro(s)
if all(v.empty for v in macro.values()):
    st.info("No FRED data yet. Click **Refresh data** (or run the daily update).")
    st.stop()

econ, cons = economy_phase_from(macro), consumer_health_from(macro)
left, right = st.columns(2)
with left:
    st.subheader(f"Cycle: {PHASE_ICON.get(econ['phase'], '–')}")
    if econ["phase"]:
        st.caption(PHASE_HELP.get(econ["phase"], ""))
    for x in econ["reasons"]:
        st.markdown(f"{'✅' if x['supports'] == econ['phase'] else '▫️'} *{x['supports']}*: {x['text']}")
with right:
    st.subheader(f"Consumer: {HEALTH_ICON.get(cons['label'], '–')}"
                 + (f" · {cons['trend']}" if cons.get("trend") else ""))
    st.caption("Spending growth, credit card borrowing, card delinquencies and sentiment, each scored from -1 to +1 "
               f"(average {cons['score']:+.2f})." if cons.get("score") is not None else "Not enough data.")
    for x in cons["reasons"]:
        st.markdown(f"{'🟢' if x['score'] > 0 else '🔴' if x['score'] < 0 else '🟡'} {x['text']}")
    st.caption("Used in the cycle phase of Consumer Discretionary and Consumer Staples.")


def describe(sid: str, x: pd.Series) -> dict:
    x = x.dropna()
    if x.empty:
        return {"Series": SERIES[sid], "id": sid}
    per_year = 4 if len(x) > 1 and (x.index[-1] - x.index[-2]).days > 60 else (12 if (x.index[-1] - x.index[-2]).days > 20 else 252)
    prev = x.iloc[-2] if len(x) > 1 else None
    year = x.iloc[-1 - per_year] if len(x) > per_year else None
    pct = sid in YOY or sid == "UMCSENT"
    change = lambda a, b: (a / b - 1) * 100 if pct and b else (a - b)  # noqa: E731
    back = x.iloc[-4] if len(x) > 3 else None
    trend = None if back is None else "rising" if x.iloc[-1] > back * (1.002 if pct else 1) + (0 if pct else 0.02) \
        else "falling" if x.iloc[-1] < back * (0.998 if pct else 1) - (0 if pct else 0.02) else "flat"
    return {"Series": SERIES[sid], "id": sid, "Latest": float(x.iloc[-1]), "As of": x.index[-1].date(),
            "vs previous": change(x.iloc[-1], prev) if prev is not None else None,
            "vs a year ago": change(x.iloc[-1], year) if year is not None else None,
            "unit": "%" if pct else "pts", "Trend": {"rising": "▲ rising", "falling": "▼ falling", "flat": "▶ flat"}.get(trend, "")}


table = pd.DataFrame([describe(sid, macro.get(sid, pd.Series(dtype=float))) for sid in SERIES])
st.dataframe(table, hide_index=True, width="stretch", column_config={
    "id": st.column_config.TextColumn("FRED id"), "Latest": st.column_config.NumberColumn(format="%,.2f"),
    "vs previous": st.column_config.NumberColumn(format="%+.2f", help="Percent for levels, points for rates"),
    "vs a year ago": st.column_config.NumberColumn(format="%+.2f"), "unit": st.column_config.TextColumn("Change in")})

years = st.select_slider("Charts", ["2Y", "5Y", "10Y", "20Y"], value="10Y", key="econ_years")
days = {"2Y": 730, "5Y": 1826, "10Y": 3652, "20Y": 7305}[years]
cols = st.columns(2)
for n, sid in enumerate(SERIES):
    x = macro.get(sid, pd.Series(dtype=float)).dropna()
    if x.empty:
        continue
    per_year = 4 if (x.index[-1] - x.index[-2]).days > 60 else 12
    y, label = ((x / x.shift(per_year) - 1) * 100, "% a year") if sid in YOY else (x, "")
    y = y[y.index >= y.index.max() - pd.Timedelta(days=days)].dropna()
    fig = go.Figure(go.Scatter(x=y.index, y=y.values, line=dict(width=1.4)))
    if sid in YOY or sid == "T10Y2Y":
        fig.add_hline(y=0, line_dash="dot", line_width=1)
    fig.update_layout(height=230, margin=dict(l=10, r=10, t=30, b=10), showlegend=False,
                      title=dict(text=f"{SERIES[sid]}{' - ' + label if label else ''}", font=dict(size=13)))
    cols[n % 2].plotly_chart(fig, width="stretch")
st.caption("Singapore and Hong Kong retail series are not included yet (SingStat / C&SD access to be confirmed).")
