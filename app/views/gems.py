"""Hidden gems: good, reasonably priced companies that few people follow (v2 FR-64..FR-68)."""
from __future__ import annotations

import pandas as pd
import streamlit as st
from sqlalchemy import select

from analytics.gems import GemRules, screen
from analytics.industries import latest_date, peer_context_all, valuation_frame
from app.state import busy, ingestor, start_job
from config import load_settings
from db.models import IndustrySnapshot, Ticker
from db.session import session_scope
from providers.base import ProviderError
from providers.markets import MARKETS

settings = load_settings()
is_busy = busy()
st.title("Hidden gems")
st.caption("Profitable, reasonably priced companies with little attention: few analysts, low trading and institutional "
           "ownership, smaller size (ranked within each market). Less-followed stocks can be mispriced, but they are "
           "also riskier and harder to trade. Research aid, not financial advice.")

unis = (settings.get("ideas") or {}).get("universes") or []
if not {"SP400", "SP600"} & set(unis):
    st.info("Tip: switch on **S&P MidCap 400** and **S&P SmallCap 600** in Settings > Ideas & smart money for many more "
            "less-followed companies. The first daily run after that downloads ~1,000 more stocks (prices a few minutes, "
            "fundamentals about 35 minutes once, then weekly).")

with session_scope() as s:
    snap = latest_date(s, IndustrySnapshot)
if snap is None:
    st.info("No data yet: the screen uses the daily industry build. Run **Rebuild industries** on the Industries page "
            "or the daily update on the Ideas page.")
    st.stop()


@st.cache_data(show_spinner=False, ttl=3600)
def load(snap_key: str):
    with session_scope() as s:
        val = valuation_frame(s)
        ctx = peer_context_all(s)
        tk = {t.symbol: (t.name, t.on_watchlist) for t in s.scalars(select(Ticker))}
    val["pe_pct_industry"] = val["symbol"].map(lambda x: (ctx.get(x) or {}).get("pe_pct"))
    val["name"] = val["symbol"].map(lambda x: (tk.get(x) or (None, False))[0])
    val["watch"] = val["symbol"].map(lambda x: (tk.get(x) or (None, False))[1])
    return val


val = load(str(snap))
markets = [m for m in MARKETS if m in set(val["market"])]
c = st.columns([1.2, 1, 1, 1])
market = c[0].segmented_control("Market", markets, default=markets[0] if markets else None, key="gem_market") or "US"
max_att = c[1].slider("Max attention", 0.05, 1.0, 0.35, 0.05, key="gem_att",
                      help="0 = least followed stock in its market, 1 = most followed")
floor = c[2].number_input("Min daily traded value", 0, 100_000_000,
                          int(min((settings.get("ideas") or {}).get("min_dollar_volume", 2_000_000), 1_000_000)),
                          step=250_000, key="gem_floor",
                          help="Median of the last 20 days in the listing currency, so a position can be traded (FR-67)")
cov = c[3].slider("Min data coverage", 0.0, 1.0, 0.6, 0.05, key="gem_cov",
                  help="Share of the inputs with data; smaller companies often have gaps (FR-68)")
with st.expander("Quality and value thresholds", icon=":material/tune:"):
    c = st.columns(5)
    rules = GemRules(max_attention=max_att, min_dollar_volume=float(floor), min_coverage=cov,
                     min_roe=c[0].slider("Min ROE %", 0, 40, 10, key="gem_roe") / 100,
                     max_debt_to_equity=float(c[1].number_input("Max debt/equity %", 0, 1000, 150, step=25, key="gem_de")),
                     max_peer_pct=c[2].slider("Max P/E pct vs peers", 0, 100, 50, key="gem_peer") / 100,
                     max_own_pct=c[3].slider("Max P/E pct vs own history", 0, 100, 50, key="gem_own") / 100,
                     max_peg=float(c[4].number_input("Max PEG", 0.0, 10.0, 1.5, step=0.25, key="gem_peg")))
    strict = st.toggle("Only stocks that pass every quality check and at least 2 value checks", value=True, key="gem_strict")

res = screen(val[val["market"] == market], rules)
base = val[(val["market"] == market) & val["attention"].notna()]
st.caption(f"{len(base)} {market} stocks have an attention score; {len(res)} pass the attention, trading and coverage "
           f"filters" + (f"; {int((res['q_ok'] & res['v_ok']).sum())} also pass the quality and value checks." if len(res) else "."))
if strict and len(res):
    res = res[res["q_ok"] & res["v_ok"]]
if res.empty:
    st.info("No stocks match. Loosen the filters, or add the S&P 400 / 600 universes for more small and mid caps.")
    st.stop()

show = res.assign(flag=res["thin"].map(lambda t: "⚠ thin" if t else ""),
                  mine=res["watch"].map(lambda w: "👁" if w else ""))
for col in ("dividend_yield", "roe", "profit_margin", "ret_6m"):
    show[col] = show[col] * 100
ev = st.dataframe(
    show[["mine", "symbol", "name", "sector", "industry", "gem_score", "quality", "value", "attention", "analysts",
          "pe", "pe_pct_industry", "peg", "roe", "profit_margin", "dividend_yield", "ret_6m", "market_cap",
          "dollar_volume", "flag"]],
    hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row", key="gem_tbl",
    column_config={
        "mine": st.column_config.TextColumn("", help="👁 on watchlist", width="small"),
        "symbol": "Symbol", "name": "Name", "sector": "Sector", "industry": "Industry",
        "gem_score": st.column_config.NumberColumn("Score", format="%.2f", help="Quality checks passed + value checks "
                                                   "passed (each as a share) + half of (1 - attention)"),
        "quality": "Quality", "value": "Value",
        "attention": st.column_config.ProgressColumn("Attention", min_value=0.0, max_value=1.0, format="%.2f"),
        "analysts": st.column_config.NumberColumn("Analysts", format="%.0f"),
        "pe": st.column_config.NumberColumn("P/E", format="%.1f"),
        "pe_pct_industry": st.column_config.ProgressColumn("P/E vs peers", min_value=0.0, max_value=1.0, format="percent"),
        "peg": st.column_config.NumberColumn("PEG", format="%.2f"),
        "roe": st.column_config.NumberColumn("ROE", format="%.0f%%"),
        "profit_margin": st.column_config.NumberColumn("Margin", format="%.1f%%"),
        "dividend_yield": st.column_config.NumberColumn("Yield", format="%.2f%%"),
        "ret_6m": st.column_config.NumberColumn("6M", format="%+.1f%%"),
        "market_cap": st.column_config.NumberColumn("Market cap", format="compact"),
        "dollar_volume": st.column_config.NumberColumn("Daily traded", format="compact"),
        "flag": st.column_config.TextColumn("", help="⚠ thin: traded value under twice the floor"),
    })
rows = ev.selection.rows if ev and ev.selection else []
r = show.iloc[rows[0]] if rows else show.iloc[0]
st.markdown(f"**{r['symbol']} · {r['name'] or ''}**  (attention {r['attention']:.2f}, data coverage {r['coverage']:.0%})")
left, right = st.columns(2)
for col, group in ((left, "quality"), (right, "value")):
    with col:
        st.markdown(f"*{group.title()}*")
        for g, text, ok in r["checks"]:
            if g == group:
                st.markdown(f"{'✅' if ok else '❌' if ok is False else '▫️'} {text}")
b = st.columns([1, 1, 4])
if b[0].button("Open detail", icon=":material/open_in_new:", key="gem_open"):
    st.session_state["ticker"] = r["symbol"]
    st.switch_page("views/ticker.py")
if not r["watch"] and b[1].button("Add to watchlist", icon=":material/add:", disabled=is_busy, key="gem_add"):
    try:
        ingestor().add_ticker(r["symbol"])
    except (ValueError, ProviderError) as exc:
        st.warning(str(exc))
    else:
        start_job("backfill", [r["symbol"]])
        st.rerun()
st.caption("Attention ignores news and social mentions: news is only collected for watchlist stocks, so counting it "
           "would bias the score. Analyst counts and ownership come from the weekly fundamentals refresh.")
