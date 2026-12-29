"""Ideas: the daily top picks per investing profile, browsable by date."""
from __future__ import annotations

from datetime import date

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from sqlalchemy import func, select

from analytics.ideas import performance, snapshot_dates
from analytics.signals import PROFILES, THRESHOLD
from app.state import ICON, busy, ingestor, start_job
from config import load_settings
from db.models import IdeaSnapshot, Job, UniverseMember
from db.session import session_scope
from ingestion.universe import UNIVERSES
from providers.base import ProviderError

settings = load_settings()
cfg = settings.get("ideas") or {}
is_busy = busy()

st.title("Ideas")
st.caption("A daily, rule-based screen of the stocks in your chosen universes, ranked separately for each "
           "investing style, with the reasons behind every pick. Research aid only, not financial advice: "
           "always read the reasons and check the business yourself. Each day's list is saved, so you can "
           "go back to any date and see how its picks have done since.")

with session_scope() as s:
    dates = snapshot_dates(s)
    n_members = s.scalar(select(func.count()).select_from(UniverseMember)) or 0
    last_daily = s.scalar(select(Job).where(Job.type == "daily").order_by(Job.id.desc()).limit(1))

c1, c2, c3 = st.columns([1.2, 1.2, 4], vertical_alignment="center")
if c1.button("Run daily update", type="primary", disabled=is_busy, icon=":material/play_arrow:",
             help="Watchlist, screening universe, smart money, then today's ideas"):
    if start_job("daily") is not None:
        st.rerun()
if c2.button("Rebuild today's ideas", disabled=is_busy, icon=":material/refresh:",
             help="Re-score with the data already stored (fast)"):
    if start_job("ideas") is not None:
        st.rerun()
if last_daily and last_daily.finished_at:
    c3.caption(f"Last daily run: {last_daily.finished_at:%Y-%m-%d %H:%M} UTC ({last_daily.status}).")

if not dates:
    st.info(
        f"No ideas yet. Click **Run daily update**. The first run downloads about 5 years of prices for "
        f"~{n_members or 600} stocks (S&P 500, Nasdaq-100, STI 30), their fundamentals, 13F holdings, insider "
        "and House trades, so it can take 30-90 minutes; later runs take a few minutes. The app stays usable "
        "while it runs. Set **SEC_USER_AGENT** in Settings > API keys first, or the smart-money steps are skipped.")
    st.stop()

# ---------------------------------------------------------------- controls
tab_day, tab_track = st.tabs(["Picks by day", "Track record"])
with tab_day:
    f = st.columns([1.3, 3, 2.5])
    day = f[0].date_input("Day", value=dates[0], min_value=dates[-1], max_value=dates[0], format="YYYY-MM-DD")
    shown_day = next((d for d in dates if d <= day), dates[-1])
    if shown_day != day:
        f[0].caption(f"No list saved for {day}; showing {shown_day}.")
    default_profile = settings.get("signal_profile") if settings.get("signal_profile") in PROFILES else "long_term"
    profile = f[1].segmented_control("Investing style", list(PROFILES), default=default_profile,
                                     format_func=lambda k: PROFILES[k].label, key="idea_profile") or default_profile
    unis = f[2].multiselect("From", [u for u in UNIVERSES], default=[u for u in UNIVERSES],
                            format_func=UNIVERSES.get, help="Only show picks that belong to these lists")
    prof = PROFILES[profile]
    st.markdown(f"**{prof.label}** · {prof.horizon} · {prof.description}")

    with session_scope() as s:
        rows = list(s.scalars(select(IdeaSnapshot).where(IdeaSnapshot.snap_date == shown_day,
                                                         IdeaSnapshot.profile == profile)
                              .order_by(IdeaSnapshot.rank)))
        rows = [r for r in rows if not unis or set((r.universes or "").split(",")) & set(unis)]
        perf = performance(s, rows)

    if not rows:
        st.info("No picks for this style and filter on that day.")
    else:
        beat = [p for p in perf.values() if p["change"] is not None and p["benchmark_change"] is not None]
        if shown_day < date.today() and beat:
            avg = sum(p["change"] for p in beat) / len(beat)
            bavg = sum(p["benchmark_change"] for p in beat) / len(beat)
            wins = sum(p["change"] > p["benchmark_change"] for p in beat)
            m = st.columns(3)
            m[0].metric(f"Average change since {shown_day}", f"{avg * 100:+.2f}%")
            m[1].metric("Benchmark (each market's)", f"{bavg * 100:+.2f}%",
                        help="SPY for US, STI ETF for Singapore, Tracker Fund for Hong Kong, ASPI for Sri Lanka")
            m[2].metric("Picks beating benchmark", f"{wins} of {len(beat)}")

        table = pd.DataFrame([{
            "#": r.rank, "Ticker": r.symbol, "Name": r.name, "Ccy": r.currency,
            "Signal": f"{ICON[1 if r.score >= THRESHOLD else 0]} {r.verdict}", "Score": r.score,
            "Price then": r.price, "Now": perf[r.symbol]["now"],
            "Since": (perf[r.symbol]["change"] or 0) * 100 if perf[r.symbol]["change"] is not None else None,
            "Why": " · ".join(x["name"] for x in (r.reasons or [])[:3]),
            "Lists": ", ".join(UNIVERSES.get(u, u) for u in (r.universes or "").split(",") if u),
        } for r in rows])
        st.dataframe(table, hide_index=True, width="stretch", column_config={
            "Score": st.column_config.ProgressColumn(min_value=-2.0, max_value=2.0, format="%.2f"),
            "Price then": st.column_config.NumberColumn(format="%.2f"),
            "Now": st.column_config.NumberColumn(format="%.2f"),
            "Since": st.column_config.NumberColumn("Since then", format="%+.2f%%",
                                                   help="Price change since that day (split-adjusted)"),
            "Why": st.column_config.TextColumn(width="large"),
        })

        for r in rows:
            with st.expander(f"{r.rank}. {r.symbol} · {r.name or ''} · score {r.score:+.2f}"):
                if r.ai_note:
                    st.markdown(f"✨ {r.ai_note}")
                for x in r.reasons or []:
                    arrow = "▲" if x["score"] > 0 else "▼" if x["score"] < 0 else "•"
                    st.markdown(f"{arrow} **{x['name']}**: {x['detail']}")
                lv = r.levels or {}
                if lv:
                    st.caption(" · ".join(f"{k.replace('_', ' ')}: {v:,.2f}" for k, v in lv.items())
                               + f" ({r.currency or ''}, as of {shown_day})")
                b = st.columns([1, 1, 4])
                if b[0].button("Add to watchlist", key=f"add_{shown_day}_{profile}_{r.symbol}", disabled=is_busy):
                    try:
                        ingestor().add_ticker(r.symbol)
                    except (ValueError, ProviderError) as exc:
                        st.warning(str(exc))
                    else:
                        start_job("backfill", [r.symbol])
                        st.toast(f"{r.symbol} added; loading its full history and news.")
                if b[1].button("Open detail", key=f"open_{shown_day}_{profile}_{r.symbol}"):
                    st.session_state["ticker"] = r.symbol
                    st.switch_page("views/ticker.py")

# ---------------------------------------------------------------- track record
with tab_track:
    st.caption("How each day's picks have done since that day, versus the benchmark (price change only, "
               "split-adjusted, dividends excluded). Past results don't predict future ones.")
    tp = st.segmented_control("Style", list(PROFILES), default=profile if dates else "long_term",
                              format_func=lambda k: PROFILES[k].label, key="track_profile") or "long_term"
    recs = []
    with session_scope() as s:
        for d in dates[:120]:
            rws = list(s.scalars(select(IdeaSnapshot).where(IdeaSnapshot.snap_date == d, IdeaSnapshot.profile == tp)))
            pf = [v for v in performance(s, rws).values() if v["change"] is not None and v["benchmark_change"] is not None]
            if pf:
                recs.append({"day": d, "picks": sum(x["change"] for x in pf) / len(pf) * 100,
                             "benchmark": sum(x["benchmark_change"] for x in pf) / len(pf) * 100,
                             "beat": sum(x["change"] > x["benchmark_change"] for x in pf) / len(pf)})
    if len(recs) < 2:
        st.info("The track record builds up as daily lists accumulate.")
    else:
        df = pd.DataFrame(recs).sort_values("day")
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=df["day"], y=df["picks"], name="Picks (avg change since)", mode="lines+markers"))
        fig.add_trace(go.Scatter(x=df["day"], y=df["benchmark"], name="Benchmark", line=dict(dash="dash")))
        fig.update_layout(height=340, margin=dict(l=10, r=10, t=10, b=10), yaxis_ticksuffix="%",
                          hovermode="x unified", legend=dict(orientation="h", y=1.1, x=0))
        st.plotly_chart(fig, width="stretch")
        st.dataframe(df.sort_values("day", ascending=False), hide_index=True, width="stretch", column_config={
            "picks": st.column_config.NumberColumn("Picks %", format="%+.2f"),
            "benchmark": st.column_config.NumberColumn("Benchmark %", format="%+.2f"),
            "beat": st.column_config.ProgressColumn("Share beating", min_value=0.0, max_value=1.0, format="percent"),
        })
