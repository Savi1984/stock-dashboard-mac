"""Forecasts: probability ranges from history, sector and theme outlooks, track record (v2 FR-85..FR-90)."""
from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from analytics.forecast import (
    MIN_SAMPLES,
    base_rates_age,
    log_sector_forecast,
    log_stock_forecast,
    phase_odds,
    sector_outlook,
    stock_outlook,
    track_record,
)
from analytics.industries import economy_phase, industry_frame
from analytics.signals import PROFILES
from analytics.trends import momentum, theme_frame
from analytics.valuation import key_numbers
from app.state import busy, cached_signals, data_version, last_price_dates, start_job, tickers
from config import load_settings
from db.models import Ticker
from db.session import session_scope

settings = load_settings()
is_busy = busy()
PHASE_ICON = {"Early": "🌱 Early", "Mid": "☀️ Mid", "Late": "🍂 Late", "Downturn": "❄️ Downturn", "Mixed": "⚖️ Mixed"}

st.title("Forecasts")
st.caption("Not predictions of a price: ranges of what happened before in similar situations, with the number of past "
           "cases behind each figure. Every forecast shown is logged and later checked against what actually "
           "happened (Track record). Past patterns can break; this is a research aid, not financial advice.")

with session_scope() as s:
    age = base_rates_age(s)
c1, c2 = st.columns([1.3, 5], vertical_alignment="center")
if c1.button("Rebuild forecasts", type="primary", disabled=is_busy, icon=":material/refresh:",
             help="Re-scores every stored stock at each past month-end (a few minutes). Also runs weekly in the daily run."):
    if start_job("forecast") is not None:
        st.rerun()
c2.caption(f"Base rates built on {age}." if age else "Base rates not built yet: click **Rebuild forecasts**.")

tab_stock, tab_sector, tab_theme, tab_track = st.tabs(["Stock outlook", "Sector outlook", "Theme outlook",
                                                       "Track record"])

# ---------------------------------------------------------------- stocks (FR-85, FR-89, FR-90)
with tab_stock:
    ts = tickers()
    syms = [t.symbol for t in ts]
    c = st.columns([2, 3])
    sym = c[0].text_input("Stock", value=st.session_state.get("ticker") or (syms[0] if syms else ""), key="fc_sym").strip().upper()
    saved = settings.get("signal_profile") if settings.get("signal_profile") in PROFILES else "long_term"
    profile = c[1].segmented_control("Profile", list(PROFILES), default=saved, key="fc_profile",
                                     format_func=lambda k: PROFILES[k].label) or saved
    with session_scope() as s:
        t = s.get(Ticker, sym) if sym else None
        econ = economy_phase(s)["phase"]
    if not age:
        st.info("Build the base rates first (**Rebuild forecasts**).")
    elif t is None:
        st.info("Pick a stock that is on your watchlist or in a screening universe.")
    else:
        sig = cached_signals(sym, data_version(t, last_price_dates().get(sym)))
        if not sig:
            st.info("No price data for this stock yet.")
        else:
            a = sig[profile]
            with session_scope() as s:
                out = stock_outlook(s, a["score"], profile, econ)
                price = key_numbers(s, sym).price
                log_stock_forecast(s, sym, profile, a["score"], econ, out, price)  # FR-88: what is shown is logged
            st.markdown(f"**{sym}** · {PROFILES[profile].label} score **{a['score']:+.2f}** ({a['verdict']}) · "
                        f"US economy {PHASE_ICON.get(econ, '–')}")
            rows = []
            for h, o in out.items():
                if not o["enough"]:
                    rows.append({"Horizon": h, "Chance of a gain": None, "Bad case (10%)": None, "Typical (median)": None,
                                 "Good case (90%)": None, "Past cases": o["n"], "Based on": "not enough history"})
                else:
                    rows.append({"Horizon": h, "Chance of a gain": o["p_up"], "Bad case (10%)": o["p10"] * 100,
                                 "Typical (median)": o["p50"] * 100, "Good case (90%)": o["p90"] * 100,
                                 "Past cases": o["n"], "Based on": f"{o['basis']}, {o['stocks']} stocks"})
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", column_config={
                "Chance of a gain": st.column_config.ProgressColumn(min_value=0.0, max_value=1.0, format="percent"),
                "Bad case (10%)": st.column_config.NumberColumn(format="%+.1f%%", help="1 in 10 did worse"),
                "Typical (median)": st.column_config.NumberColumn(format="%+.1f%%"),
                "Good case (90%)": st.column_config.NumberColumn(format="%+.1f%%", help="1 in 10 did better"),
                "Based on": st.column_config.TextColumn(width="large")})
            ok = [(h, o) for h, o in out.items() if o["enough"]]
            if ok:
                fig = go.Figure()
                for h, o in ok:
                    fig.add_trace(go.Scatter(x=[o["p10"] * 100, o["p90"] * 100], y=[h, h], mode="lines",
                                             line=dict(width=10), name=h, showlegend=False))
                    fig.add_trace(go.Scatter(x=[o["p50"] * 100], y=[h], mode="markers", marker=dict(size=12, color="black"),
                                             showlegend=False, hovertemplate=f"median {o['p50'] * 100:+.1f}%"))
                fig.add_vline(x=0, line_dash="dot")
                fig.update_layout(height=240, margin=dict(l=10, r=10, t=10, b=10), xaxis_ticksuffix="%",
                                  xaxis_title="Total return range (10th to 90th percentile, dot = median)")
                st.plotly_chart(fig, width="stretch")
            st.caption(f"From stocks that had a {PROFILES[profile].label} score in the same band at past month-ends "
                       f"(and, with at least {MIN_SAMPLES} cases, the same economy phase). Overlapping periods and "
                       "today's index members only, so the ranges are indicative.")
            if ok and st.button("Explain in words (AI)", icon=":material/auto_awesome:", key=f"fc_ai_{sym}_{profile}"):
                from ingestion import ai

                facts = "; ".join(f"{h}: {o['p_up'] * 100:.0f}% chance of a gain, 10th pct {o['p10'] * 100:+.1f}%, "
                                  f"median {o['p50'] * 100:+.1f}%, 90th pct {o['p90'] * 100:+.1f}% ({o['n']} past cases)"
                                  for h, o in ok)
                prompt = (f"Stock {sym}. {PROFILES[profile].label} signal score {a['score']:+.2f} ({a['verdict']}). "
                          f"US economy phase: {econ}. Historical outcomes for similar situations: {facts}.")
                system = ("Explain these historical ranges to a private investor in 3-5 plain sentences. Use only the "
                          "numbers given, stress that they are ranges from past cases, not predictions; no advice.")
                with st.spinner("Asking Claude…"):
                    try:
                        st.session_state["fc_ai_text"] = ai.get_backend(settings.get("ai") or {}).complete(system, prompt)
                    except Exception as exc:  # noqa: BLE001
                        st.warning(f"AI unavailable: {exc}")
            if st.session_state.get("fc_ai_text"):
                st.info("✨ " + st.session_state["fc_ai_text"][0])
                st.caption("Wording by AI; every number comes from the table above.")

# ---------------------------------------------------------------- sectors (FR-86)
with tab_sector:
    with session_scope() as s:
        pooled, per = phase_odds(s)
        sec = industry_frame(s, "sector")
    us = sec[sec["market"] == "US"] if not sec.empty else sec
    if not pooled or us.empty:
        st.info("Needs the sector history (Rebuild forecasts) and today's sectors (Industries page).")
    else:
        rows = []
        for r in us.itertuples():
            cur = r.phase if isinstance(r.phase, str) else None
            o = sector_outlook(cur, r.name, pooled, per)
            if o:
                with session_scope() as s:
                    log_sector_forecast(s, "US", r.name, cur, o)
            rows.append({"Sector": r.name, "Now": PHASE_ICON.get(cur, "–"),
                         "Most likely in 3 months": PHASE_ICON.get(o["most_likely"], "–") if o else "–",
                         "Probability": o["p"] if o else None,
                         "All odds": ", ".join(f"{k} {v * 100:.0f}%" for k, v in o["probs"].items()) if o else
                         "no history for this phase",
                         "Past cases": o["n"] if o else None, "Based on": o["basis"] if o else ""})
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch", column_config={
            "Probability": st.column_config.ProgressColumn(min_value=0.0, max_value=1.0, format="percent"),
            "All odds": st.column_config.TextColumn(width="large")})
        st.caption("Sector phases were rebuilt for every past month with today's rules; the odds count how often each "
                   "phase was followed by each other phase three months later (the sector's own history when it has "
                   "12+ cases, otherwise all sectors). US sectors only.")

# ---------------------------------------------------------------- themes (FR-87)
with tab_theme:
    with session_scope() as s:
        mom = momentum(theme_frame(s))
    if mom.empty:
        st.info("No theme data yet (Trends page > Update trends).")
    else:
        show = mom[["theme", "outlook", "excess_12w", "excess_4w", "acceleration", "buzz"]].copy()
        for col in ("excess_12w", "excess_4w", "acceleration"):
            show[col] = show[col] * 100
        st.dataframe(show, hide_index=True, width="stretch", column_config={
            "theme": "Theme", "outlook": "Momentum",
            "excess_12w": st.column_config.NumberColumn("12 weeks vs SPY", format="%+.1f%%"),
            "excess_4w": st.column_config.NumberColumn("4 weeks vs SPY", format="%+.1f%%"),
            "acceleration": st.column_config.NumberColumn("Acceleration", format="%+.1f%%",
                                                          help="4-week excess return minus the 12-week pace"),
            "buzz": st.column_config.NumberColumn("Buzz", format="%.2fx")})
        st.caption("Whether a theme's outperformance is speeding up or fading; momentum often persists for a while "
                   "but reverses without warning.")

# ---------------------------------------------------------------- track record (FR-88)
with tab_track:
    with session_scope() as s:
        tr = track_record(s)
    m = st.columns(3)
    m[0].metric("Forecasts checked", tr["resolved"])
    m[1].metric("Waiting to be checked", tr["pending"])
    if tr["sector"]:
        m[2].metric("Sector calls right", f"{tr['sector']['hit_rate'] * 100:.0f}%",
                    help=f"{tr['sector']['n']} calls; average stated probability {tr['sector']['avg_prob'] * 100:.0f}%")
    if tr["stock"] is None:
        st.info("No forecast has reached its date yet: the first 1-month checks arrive a month after forecasts are "
                "first logged (each forecast you view, plus a weekly one per watchlist stock and sector).")
    else:
        st.markdown("**Stock ranges**")
        st.dataframe(tr["stock"], hide_index=True, width="stretch", column_config={
            "direction": st.column_config.ProgressColumn("Direction right", min_value=0.0, max_value=1.0, format="percent",
                                                         help="Gain predicted (chance ≥ 50%) and it rose, or the reverse"),
            "in_range": st.column_config.ProgressColumn("Inside the 10-90% range", min_value=0.0, max_value=1.0,
                                                        format="percent", help="About 80% if the ranges are honest"),
            "avg_return": st.column_config.NumberColumn("Average outcome", format="percent")})
        st.markdown("**Calibration**: when the forecast said X% chance of a gain, how often did it happen?")
        st.dataframe(tr["calibration"], hide_index=True, width="stretch", column_config={
            "bin": "Stated chance", "predicted": st.column_config.NumberColumn("Average stated", format="percent"),
            "actual": st.column_config.NumberColumn("Actually rose", format="percent")})
