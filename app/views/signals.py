"""Signals: rule-based buy / hold / sell suggestions per investing profile."""
from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from sqlalchemy import select

from analytics.adjust import adjust
from analytics.data import load_dividends, load_prices, load_splits
from analytics.indicators import sma
from analytics.signals import PROFILES
from app.state import (
    ICON,
    cached_signals as cached_eval,
    data_version,
    fmt_num,
    last_price_dates,
    level_alerts,
    load_targets,
    tickers,
)
from config import load_settings, save_settings
from db.models import SignalHistory, Target, utcnow
from db.session import session_scope

CATEGORY_LABELS = {"valuation": "Valuation", "income": "Income", "quality": "Quality", "trend": "Trend",
                   "momentum": "Momentum", "overextension": "Overbought / oversold",
                   "position": "52-week position", "risk": "Risk", "smart_money": "Smart money",
                   "industry": "Industry"}


st.title("Signals")
st.caption("Rule-based research aid, not financial advice. Signals compare each stock with its own "
           "history and common technical rules; they do not predict prices. Check the reasons before acting.")

ts = tickers()
if not ts:
    st.info("Add tickers on the Watchlist page first.")
    st.stop()

# ---------------------------------------------------------------- profile choice
settings = load_settings()
keys = list(PROFILES)
saved = settings.get("signal_profile") if settings.get("signal_profile") in PROFILES else "long_term"
profile = st.segmented_control("Recommendation for", keys, default=saved, key="signal_profile",
                               format_func=lambda k: PROFILES[k].label) or saved
if profile != settings.get("signal_profile"):
    save_settings({"signal_profile": profile})
prof = PROFILES[profile]
st.markdown(f"**{prof.label}** · horizon: {prof.horizon}. {prof.description}")

with st.expander("Look back: how your stocks were rated on a past day", icon=":material/calendar_month:"):
    from db.models import SignalSnapshot

    with session_scope() as s:
        snap_days = list(s.scalars(select(SignalSnapshot.snap_date).distinct()
                                   .order_by(SignalSnapshot.snap_date.desc())))
    if not snap_days:
        st.caption("Daily snapshots are saved by the daily run (Ideas page) and appear here.")
    else:
        pick = st.date_input("Day", value=snap_days[0], min_value=snap_days[-1], max_value=snap_days[0],
                             key="sig_lookback")
        shown = next((d for d in snap_days if d <= pick), snap_days[-1])
        with session_scope() as s:
            past = s.execute(select(SignalSnapshot.symbol, SignalSnapshot.verdict, SignalSnapshot.score,
                                    SignalSnapshot.price)
                             .where(SignalSnapshot.snap_date == shown, SignalSnapshot.profile == profile,
                                    SignalSnapshot.symbol.in_([t.symbol for t in ts]))).all()
        if past:
            st.caption(f"{prof.label} ratings saved on {shown}:")
            st.dataframe(pd.DataFrame(past, columns=["Ticker", "Verdict then", "Score then", "Price then"]),
                         hide_index=True, width="stretch")
        else:
            st.caption(f"No saved ratings for your watchlist on {shown}.")

# ---------------------------------------------------------------- overview
last_dates = last_price_dates()
targets = load_targets()
results: dict[str, dict] = {}
with st.spinner("Scoring tickers…"):
    for t in ts:
        r = cached_eval(t.symbol, data_version(t, last_dates.get(t.symbol)))
        if r:
            results[t.symbol] = r

if not results:
    st.info("No price data yet. Signals appear once tickers have been loaded.")
    st.stop()

rows, alerts = [], []
for t in ts:
    r = results.get(t.symbol)
    if not r:
        continue
    a = r[profile]
    rows.append({
        "Ticker": t.symbol,
        "Name": t.name,
        "Ccy": t.currency,
        "Signal": f"{ICON[a['stance']]} {a['verdict']}",
        "Score": a["score"],
        "Why": " · ".join(sg["name"] for sg in sorted(
            [sg for sg in a["signals"] if sg["score"]],
            key=lambda sg: -abs(sg["score"]) * prof.weights.get(sg["category"], 0))[:3]),
        "Buy below": a["levels"].get("buy_below"),
        "Sell above": a["levels"].get("sell_above"),
        "Stop": a["levels"].get("stop"),
        "Target": a["levels"].get("target"),
        "Data": a["coverage"],
    })
df = pd.DataFrame(rows).sort_values("Score", ascending=False)

# current prices for level alerts
with session_scope() as s:
    prices_now = {}
    for sym in df["Ticker"]:
        p = load_prices(s, sym, last_dates.get(sym))
        prices_now[sym] = float(p["close"].iloc[-1]) if not p.empty else None
df.insert(4, "Price", df["Ticker"].map(prices_now))
df["My levels"] = df["Ticker"].map(lambda sym: " ".join(level_alerts(prices_now.get(sym), targets.get(sym))))
for sym in df["Ticker"]:
    for msg in level_alerts(prices_now.get(sym), targets.get(sym)):
        alerts.append(f"**{sym}**: {msg}")

c = st.columns(4)
counts = df["Signal"].str[0].value_counts()
c[0].metric(f"🟢 {prof.verdicts[0]}", int(counts.get("🟢", 0)))
c[1].metric(f"🟡 {prof.verdicts[1]}", int(counts.get("🟡", 0)))
c[2].metric(f"🔴 {prof.verdicts[2]}", int(counts.get("🔴", 0)))
c[3].metric("My level alerts", len(alerts))
if alerts:
    st.warning("  \n".join(alerts))

st.dataframe(
    df, hide_index=True, width="stretch",
    column_config={
        "Score": st.column_config.ProgressColumn("Score", min_value=-2.0, max_value=2.0, format="%.2f",
                                                 help="-2 = strongly negative … +2 = strongly positive"),
        "Price": st.column_config.NumberColumn(format="%.3f"),
        "Buy below": st.column_config.NumberColumn(format="%.2f", help="Suggested by this profile's rules"),
        "Sell above": st.column_config.NumberColumn(format="%.2f"),
        "Stop": st.column_config.NumberColumn(format="%.2f"),
        "Target": st.column_config.NumberColumn(format="%.2f"),
        "Data": st.column_config.ProgressColumn("Data", min_value=0.0, max_value=1.0, format="percent",
                                                help="Share of this profile's rules that had enough data"),
        "Why": st.column_config.TextColumn(width="large"),
    },
)

# ---------------------------------------------------------------- detail
st.divider()
symbols = list(df["Ticker"])
default = st.session_state.get("ticker")
sym = st.selectbox("Details for", symbols, index=symbols.index(default) if default in symbols else 0)
st.session_state["ticker"] = sym
a = results[sym][profile]
t = next(x for x in ts if x.symbol == sym)
price = prices_now.get(sym)

st.subheader(f"{ICON[a['stance']]} {sym}: {a['verdict']}  ·  score {a['score']:+.2f}")
left, right = st.columns([3, 2])

with left:
    st.markdown("**Why**")
    sig = pd.DataFrame(a["signals"])
    if sig.empty:
        st.caption("No rules had enough data.")
    else:
        sig["weight"] = sig["category"].map(prof.weights)
        sig["impact"] = sig["score"] * sig["weight"]
        sig = sig.sort_values("impact", key=lambda x: -x.abs())
        sig["Signal"] = sig.apply(lambda r: f"{'▲' if r.score > 0 else '▼' if r.score < 0 else '•'} {r['name']}",
                                  axis=1)
        sig["Category"] = sig["category"].map(CATEGORY_LABELS)
        st.dataframe(sig[["Signal", "Category", "score", "weight", "detail"]], hide_index=True, width="stretch",
                     column_config={"score": st.column_config.NumberColumn("Score", format="%+.1f"),
                                    "weight": st.column_config.NumberColumn("Weight", format="%.2g"),
                                    "detail": st.column_config.TextColumn("Detail", width="large")})

with right:
    st.markdown(f"**Suggested levels** ({t.currency or 'listing currency'})")
    lv = a["levels"]
    m = st.columns(2)
    m[0].metric("Buy below", fmt_num(lv.get("buy_below")))
    m[1].metric("Sell above", fmt_num(lv.get("sell_above")))
    if lv.get("stop") or lv.get("target"):
        m = st.columns(2)
        m[0].metric("Stop-loss", fmt_num(lv.get("stop")))
        m[1].metric("Target", fmt_num(lv.get("target")))
    for n in a["level_notes"]:
        st.caption(n)

    st.markdown("**All profiles**")
    st.dataframe(pd.DataFrame([{"Profile": PROFILES[k].label,
                                "Signal": f"{ICON[v['stance']]} {v['verdict']}", "Score": v["score"]}
                               for k, v in results[sym].items()]),
                 hide_index=True, width="stretch",
                 column_config={"Score": st.column_config.NumberColumn(format="%+.2f")})

# chart with levels
with session_scope() as s:
    since = pd.Timestamp.today() - pd.Timedelta(days=800)
    adj = adjust(load_prices(s, sym, since.date()), load_dividends(s, sym, since.date()),
                 load_splits(s, sym, since.date()))
if not adj.empty:
    sc = adj["split_close"] * (adj["close"].iloc[-1] / adj["split_close"].iloc[-1])
    view = sc.index >= sc.index[-1] - pd.Timedelta(days=365)
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=sc.index[view], y=sc[view], name=sym, line=dict(width=1.6)))
    fig.add_trace(go.Scatter(x=sc.index[view], y=sma(sc, 50)[view], name="SMA 50", line=dict(width=1, dash="dot")))
    fig.add_trace(go.Scatter(x=sc.index[view], y=sma(sc, 200)[view], name="SMA 200", line=dict(width=1, dash="dash")))
    mine = targets.get(sym)
    lines = [("Suggested buy", lv.get("buy_below"), "green", "dot"), ("Suggested sell", lv.get("sell_above"), "red", "dot"),
             ("Suggested stop", lv.get("stop"), "orange", "dot"), ("Target", lv.get("target"), "teal", "dot")]
    if mine:
        lines += [("My buy", mine.buy_below, "green", "solid"), ("My sell", mine.sell_above, "red", "solid"),
                  ("My stop", mine.stop_loss, "orange", "solid")]
    for label, y, colour, dash in lines:
        if y:
            fig.add_hline(y=y, line=dict(color=colour, dash=dash, width=1),
                          annotation_text=f"{label} {y:.2f}", annotation_position="right")
    fig.update_layout(height=380, margin=dict(l=10, r=10, t=10, b=10), hovermode="x unified",
                      legend=dict(orientation="h", y=1.05, x=0))
    st.plotly_chart(fig, width="stretch")

# my levels + history
c1, c2 = st.columns(2)
with c1, st.form(f"targets_{sym}"):
    st.markdown(f"**My levels** in {t.currency or 'listing currency'} (flagged when crossed)")
    mine = targets.get(sym)
    f = st.columns(3)
    buy = f[0].number_input("Buy below", min_value=0.0, value=float(mine.buy_below or 0) if mine else 0.0,
                            format="%.3f", help="0 = not set")
    sell = f[1].number_input("Sell above", min_value=0.0, value=float(mine.sell_above or 0) if mine else 0.0,
                             format="%.3f")
    stop = f[2].number_input("Stop-loss", min_value=0.0, value=float(mine.stop_loss or 0) if mine else 0.0,
                             format="%.3f")
    note = st.text_input("Note", value=(mine.note or "") if mine else "")
    b = st.columns(3)
    if b[0].form_submit_button("Save levels", type="primary"):
        with session_scope() as s:
            row = s.get(Target, sym) or Target(symbol=sym)
            row.buy_below, row.sell_above, row.stop_loss = buy or None, sell or None, stop or None
            row.note, row.updated_at = note.strip() or None, utcnow()
            s.merge(row)
        st.rerun()
    if b[1].form_submit_button("Use suggested") and any(lv.values()):
        with session_scope() as s:
            row = s.get(Target, sym) or Target(symbol=sym)
            row.buy_below = lv.get("buy_below") or row.buy_below
            row.sell_above = lv.get("sell_above") or lv.get("target") or row.sell_above
            row.stop_loss = lv.get("stop") or row.stop_loss
            row.updated_at = utcnow()
            s.merge(row)
        st.rerun()
    if price is not None:
        st.caption(f"Current price {price:.3f} {t.currency or ''}")

with c2:
    st.markdown("**Signal changes**")
    with session_scope() as s:
        hist = s.execute(select(SignalHistory.recorded_at, SignalHistory.profile, SignalHistory.verdict,
                                SignalHistory.score)
                         .where(SignalHistory.symbol == sym).order_by(SignalHistory.id.desc()).limit(100)).all()
    if not hist:
        st.caption("No history yet; it builds up as data is updated.")
    else:
        h = pd.DataFrame(hist, columns=["When (UTC)", "profile", "Verdict", "Score"])
        only = st.toggle("This profile only", value=True)
        if only:
            h = h[h["profile"] == profile]
        h["Profile"] = h["profile"].map(lambda k: PROFILES[k].label if k in PROFILES else k)
        st.dataframe(h[["When (UTC)", "Profile", "Verdict", "Score"]], hide_index=True, width="stretch",
                     column_config={"When (UTC)": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm"),
                                    "Score": st.column_config.NumberColumn(format="%+.2f")})
