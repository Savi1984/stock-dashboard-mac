"""Industries: sectors and industries per market, cycle phases, P/E screen, economy (v2 FR-30..FR-39)."""
from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from sqlalchemy import select

from analytics.industries import (
    FRED_SERIES,
    PHASE_HELP,
    economy_phase,
    group_index,
    industry_frame,
    latest_date,
    load_macro,
    peer_context_all,
    valuation_frame,
)
from app.state import busy, owned_quantities, start_job
from db.models import IndustrySnapshot, Job, Ticker
from db.session import session_scope
from ingestion.universe import MARKET_BENCHMARKS

PHASE_ICON = {"Early": "🌱 Early", "Mid": "☀️ Mid", "Late": "🍂 Late", "Downturn": "❄️ Downturn",
              "Mixed": "⚖️ Mixed"}
from providers.markets import MARKET_NAMES, MARKETS  # noqa: E402

is_busy = busy()
st.title("Industries")
st.caption("Stocks grouped by sector and industry within each market, compared with the market's benchmark. "
           "Each sector gets a cycle phase from simple rules (relative strength, earnings trend, US economy), "
           "always with the reasons. Built daily from stored data; research aid only, not financial advice.")

with session_scope() as s:
    snap = latest_date(s, IndustrySnapshot)
    last_job = s.scalar(select(Job).where(Job.type.in_(["industries", "daily"])).order_by(Job.id.desc()).limit(1))

c1, c2 = st.columns([1.3, 5], vertical_alignment="center")
if c1.button("Rebuild industries", type="primary", disabled=is_busy, icon=":material/refresh:",
             help="Fetch FRED data, classify stocks without an industry (up to 100 per run), then rebuild "
                  "today's statistics. Also part of the daily run."):
    if start_job("industries") is not None:
        st.rerun()
if snap:
    c2.caption(f"Snapshot of {snap:%Y-%m-%d}"
               + (f" · last build {last_job.finished_at:%Y-%m-%d %H:%M} UTC ({last_job.status})"
                  if last_job and last_job.finished_at else ""))
if snap is None:
    st.info("No industry data yet. Click **Rebuild industries** (a couple of minutes), or run the daily update "
            "on the Ideas page. Stocks are grouped from the screening universe and your watchlist.")
    st.stop()


@st.cache_data(show_spinner=False, ttl=3600)
def load_frames(snap_key: str):
    with session_scope() as s:
        names = dict(s.execute(select(Ticker.symbol, Ticker.name)).all())
        watch = set(s.scalars(select(Ticker.symbol).where(Ticker.on_watchlist.is_(True))))
        val = valuation_frame(s)
        ctx = peer_context_all(s)
        return (industry_frame(s, "sector"), industry_frame(s, "industry"), val, names, watch, ctx,
                economy_phase(s))


sectors, industries, val, names, watch, ctx, economy = load_frames(str(snap))
owned = {k for k, v in owned_quantities().items() if v}
val = val.assign(name=val["symbol"].map(names),
                 pe_pct_industry=val["symbol"].map(lambda x: (ctx.get(x) or {}).get("pe_pct")),
                 peer_group=val["symbol"].map(lambda x: (ctx.get(x) or {}).get("group")))

markets = [m for m in MARKETS if m in set(sectors["market"])] or sorted(set(sectors["market"]))
market = st.segmented_control("Market", markets, default=markets[0],
                              format_func=lambda m: f"{MARKET_NAMES.get(m, m)} ({m})", key="ind_market") or markets[0]
bench = MARKET_BENCHMARKS.get(market)


def mine(group_col: str, name: str) -> str:
    syms = val[(val["market"] == market) & (val[group_col] == name)]["symbol"]
    out = [f"{x}{' 💼' if x in owned else ''}" for x in syms if x in watch or x in owned]
    return ", ".join(out)


def pct_cols(df: pd.DataFrame, cols: list[str]) -> pd.DataFrame:
    df = df.copy()
    for c in cols:
        df[c] = df[c].astype(float) * 100
    return df


PCT = lambda label, h=None: st.column_config.NumberColumn(label, format="%+.1f%%", help=h)  # noqa: E731


@st.cache_data(show_spinner="Building group index…", ttl=3600)
def rel_strength(symbols: tuple[str, ...], bench_sym: str, snap_key: str) -> pd.Series:
    with session_scope() as s:
        g = group_index(s, list(symbols))
        b = group_index(s, [bench_sym])
    if g.empty or b.empty:
        return pd.Series(dtype=float)
    both = pd.concat([g, b], axis=1, join="inner").dropna()
    return both.iloc[:, 0] / both.iloc[:, 1]


def members_table(group_col: str, name: str, key: str) -> None:
    sort_opts = {"Market cap": "market_cap", "P/E": "pe", "P/E vs industry": "pe_pct_industry",
                 "P/E vs own history": "pe_pct_own", "PEG": "peg", "Dividend yield": "dividend_yield",
                 "6-month return": "ret_6m", "12-month return": "ret_12m"}
    c1, c2 = st.columns([2, 1])
    by = c1.selectbox("Rank by", list(sort_opts), key=f"rank_{key}")
    asc = c2.toggle("Lowest first", value=by in ("P/E", "P/E vs industry", "P/E vs own history", "PEG"),
                    key=f"asc_{key}")
    df = val[(val["market"] == market) & (val[group_col] == name)].sort_values(sort_opts[by], ascending=asc,
                                                                                na_position="last")
    df = df.assign(mine=df["symbol"].map(lambda x: "💼" if x in owned else "👁" if x in watch else ""))
    show = pct_cols(df, ["dividend_yield", "ret_3m", "ret_6m", "ret_12m"])
    ev = st.dataframe(
        show[["mine", "symbol", "name", "industry", "pe", "pe_pct_industry", "pe_pct_own", "forward_pe", "peg",
              "price_to_book", "dividend_yield", "ret_3m", "ret_6m", "ret_12m", "market_cap"]],
        hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row", key=f"tbl_{key}",
        column_config=COLS)
    rows = ev.selection.rows if ev and ev.selection else []
    if rows and st.button(f"Open {show.iloc[rows[0]]['symbol']}", icon=":material/open_in_new:", key=f"open_{key}"):
        st.session_state["ticker"] = show.iloc[rows[0]]["symbol"]
        st.switch_page("views/ticker.py")


COLS = {
    "mine": st.column_config.TextColumn("", help="💼 owned · 👁 on watchlist", width="small"),
    "symbol": "Symbol", "name": "Name", "industry": "Industry",
    "pe": st.column_config.NumberColumn("P/E", format="%.1f", help="Blank: negative earnings (n/m)"),
    "pe_pct_industry": st.column_config.ProgressColumn("P/E vs peers", min_value=0.0, max_value=1.0,
                                                       format="percent",
                                                       help="Share of industry peers with a lower P/E"),
    "pe_pct_own": st.column_config.ProgressColumn("P/E vs own history", min_value=0.0, max_value=1.0,
                                                  format="percent"),
    "forward_pe": st.column_config.NumberColumn("Fwd P/E", format="%.1f"),
    "peg": st.column_config.NumberColumn("PEG", format="%.2f"),
    "price_to_book": st.column_config.NumberColumn("P/B", format="%.2f"),
    "dividend_yield": st.column_config.NumberColumn("Yield", format="%.2f%%"),
    "ret_3m": PCT("3M"), "ret_6m": PCT("6M"), "ret_12m": PCT("12M"),
    "market_cap": st.column_config.NumberColumn("Market cap", format="compact"),
}

tab_sec, tab_ind, tab_screen, tab_econ = st.tabs(["Sectors", "Industries", "P/E screen", "Economy"])

# ---------------------------------------------------------------- sectors
with tab_sec:
    sec = sectors[sectors["market"] == market].sort_values("excess_6m", ascending=False, na_position="last")
    sec = sec.assign(phase_label=sec["phase"].map(lambda p: PHASE_ICON.get(p, "–")),
                     my=sec["name"].map(lambda n: mine("sector", n)))
    show = pct_cols(sec, ["median_yield", "ret_3m", "ret_6m", "ret_12m", "excess_3m", "excess_6m", "excess_12m",
                          "eps_growth"])
    st.dataframe(
        show[["name", "phase_label", "members", "median_pe", "median_yield", "ret_3m", "ret_6m", "ret_12m",
              "excess_6m", "excess_12m", "eps_growth", "my"]],
        hide_index=True, width="stretch",
        column_config={
            "name": "Sector", "phase_label": st.column_config.TextColumn(
                "Cycle phase", help=" · ".join(f"{k}: {v}" for k, v in PHASE_HELP.items())),
            "members": st.column_config.NumberColumn("Stocks"),
            "median_pe": st.column_config.NumberColumn("Median P/E", format="%.1f"),
            "median_yield": st.column_config.NumberColumn("Median yield", format="%.2f%%"),
            "ret_3m": PCT("3M", "Equal-weight average return of the sector's stocks"),
            "ret_6m": PCT("6M"), "ret_12m": PCT("12M"),
            "excess_6m": PCT(f"6M vs {bench}", "Sector return minus the benchmark's"),
            "excess_12m": PCT(f"12M vs {bench}"),
            "eps_growth": PCT("EPS growth", "Median trailing EPS growth over a year"),
            "my": st.column_config.TextColumn("My stocks", help="💼 = owned"),
        })
    if (sec["members"] < 5).any():
        st.caption("Sectors with few stocks give noisy statistics; phases need at least 3.")

    with st.expander("Why each sector got its phase", icon=":material/help:"):
        for r in sec.itertuples():
            if not isinstance(r.phase, str):
                continue
            st.markdown(f"**{r.name}: {PHASE_ICON[r.phase]}**")
            for x in r.reasons or []:
                mark = "✅" if x["supports"] == r.phase else "▫️"
                st.markdown(f"{mark} *{x['supports']}* (+{x['points']:g}): {x['text']}")

    st.markdown(f"**Relative strength vs {bench} (1 year)**")
    st.caption("Equal-weight index of the sector's stocks divided by the benchmark. Rising = beating the market.")
    choices = list(sec["name"])
    picked = st.multiselect("Sectors", choices, default=choices[:3], key="rs_pick", label_visibility="collapsed")
    if picked and bench:
        fig = go.Figure()
        for name in picked:
            syms = tuple(sorted(val[(val["market"] == market) & (val["sector"] == name)]["symbol"]))
            rs = rel_strength(syms, bench, str(snap))
            if not rs.empty:
                fig.add_trace(go.Scatter(x=rs.index, y=rs.values, name=name, line=dict(width=1.6)))
        fig.add_hline(y=1.0, line_dash="dot", line_width=1)
        fig.update_layout(height=380, margin=dict(l=10, r=10, t=10, b=10), hovermode="x unified",
                          legend=dict(orientation="h", y=1.08, x=0), yaxis_title=f"vs {bench} (start = 1)")
        st.plotly_chart(fig, width="stretch")

    st.markdown("**Stocks in a sector**")
    if choices:
        pick = st.selectbox("Sector", choices, key="sec_drill")
        members_table("sector", pick, "sec")

# ---------------------------------------------------------------- industries
with tab_ind:
    ind = industries[industries["market"] == market]
    c1, c2 = st.columns([2, 1])
    sec_filter = c1.multiselect("Sector", sorted(ind["sector"].dropna().unique()), key="ind_sec")
    min_n = c2.number_input("Min stocks", 1, 50, 3, key="ind_min")
    if sec_filter:
        ind = ind[ind["sector"].isin(sec_filter)]
    ind = ind[ind["members"] >= min_n].sort_values("excess_6m", ascending=False, na_position="last")
    ind = ind.assign(my=ind["name"].map(lambda n: mine("industry", n)))
    show = pct_cols(ind, ["median_yield", "ret_3m", "ret_6m", "ret_12m", "excess_6m", "excess_12m", "eps_growth"])
    st.dataframe(
        show[["name", "sector", "members", "median_pe", "median_yield", "ret_3m", "ret_6m", "ret_12m", "excess_6m",
              "excess_12m", "eps_growth", "my"]],
        hide_index=True, width="stretch",
        column_config={
            "name": "Industry", "sector": "Sector", "members": st.column_config.NumberColumn("Stocks"),
            "median_pe": st.column_config.NumberColumn("Median P/E", format="%.1f"),
            "median_yield": st.column_config.NumberColumn("Median yield", format="%.2f%%"),
            "ret_3m": PCT("3M"), "ret_6m": PCT("6M"), "ret_12m": PCT("12M"),
            "excess_6m": PCT(f"6M vs {bench}"), "excess_12m": PCT(f"12M vs {bench}"),
            "eps_growth": PCT("EPS growth"), "my": st.column_config.TextColumn("My stocks"),
        })
    n_unclassified = int(val[(val["market"] == market) & val["industry"].isna()].shape[0])
    if n_unclassified:
        st.caption(f"{n_unclassified} stocks have no industry yet; up to 100 are classified per build.")
    if not ind.empty:
        pick = st.selectbox("Industry", list(ind["name"]), key="ind_drill")
        members_table("industry", pick, "ind")

# ---------------------------------------------------------------- P/E screen
with tab_screen:
    st.caption("Filter every stored stock (screening universe and watchlist) by valuation. Percentiles: 0% = "
               "cheapest. \"vs peers\" compares with the same industry in the same market (or the sector when the "
               "industry has fewer than 5 stocks with a P/E).")
    df = val[val["market"] == market]
    f1, f2, f3 = st.columns(3)
    secs = f1.multiselect("Sectors", sorted(df["sector"].dropna().unique()), key="scr_sec")
    pe_lo, pe_hi = f2.slider("P/E range", 0.0, 100.0, (0.0, 40.0), step=1.0, key="scr_pe")
    peg_max = f3.number_input("Max PEG (0 = any)", 0.0, 10.0, 0.0, step=0.25, key="scr_peg")
    g1, g2, g3 = st.columns(3)
    own_max = g1.slider("Max P/E percentile vs own history", 0, 100, 100, key="scr_own") / 100
    peer_max = g2.slider("Max P/E percentile vs peers", 0, 100, 100, key="scr_peer") / 100
    only_mine = g3.toggle("Only my watchlist", key="scr_mine")
    df = df[df["pe"].between(pe_lo, pe_hi)]
    if secs:
        df = df[df["sector"].isin(secs)]
    if peg_max:
        df = df[df["peg"].notna() & (df["peg"] <= peg_max)]
    if own_max < 1:
        df = df[df["pe_pct_own"].notna() & (df["pe_pct_own"] <= own_max)]
    if peer_max < 1:
        df = df[df["pe_pct_industry"].notna() & (df["pe_pct_industry"] <= peer_max)]
    if only_mine:
        df = df[df["symbol"].isin(watch | owned)]
    df = df.sort_values("pe")
    df = df.assign(mine=df["symbol"].map(lambda x: "💼" if x in owned else "👁" if x in watch else ""))
    st.markdown(f"**{len(df)} stocks**")
    show = pct_cols(df, ["dividend_yield", "ret_3m", "ret_6m", "ret_12m"])
    ev = st.dataframe(
        show[["mine", "symbol", "name", "sector", "industry", "pe", "pe_pct_industry", "pe_pct_own", "forward_pe",
              "peg", "price_to_book", "dividend_yield", "ret_6m", "market_cap"]],
        hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row", key="scr_tbl",
        column_config=COLS | {"sector": "Sector"})
    rows = ev.selection.rows if ev and ev.selection else []
    if rows and st.button(f"Open {show.iloc[rows[0]]['symbol']}", icon=":material/open_in_new:", key="scr_open"):
        st.session_state["ticker"] = show.iloc[rows[0]]["symbol"]
        st.switch_page("views/ticker.py")

# ---------------------------------------------------------------- economy
with tab_econ:
    if economy.get("phase"):
        st.subheader(f"US economy: {PHASE_ICON[economy['phase']]}")
        st.caption(PHASE_HELP[economy["phase"]] + f" Latest data: {economy['as_of']}. "
                   "Applies to all markets as a background signal (FRED covers the US).")
        for x in economy["reasons"]:
            mark = "✅" if x["supports"] == economy["phase"] else "▫️"
            st.markdown(f"{mark} *{x['supports']}* (+{x['points']:g}): {x['text']}")
    else:
        st.info("No FRED data yet: it is fetched by **Rebuild industries** and the daily run.")
    with session_scope() as s:
        series = {sid: load_macro(s, sid) for sid in FRED_SERIES}
    cols = st.columns(len(series))
    for col, (sid, sr) in zip(cols, series.items()):
        with col:
            st.markdown(f"**{FRED_SERIES[sid]}**")
            sr = sr[sr.index >= sr.index.max() - pd.Timedelta(days=3653)] if not sr.empty else sr
            if sr.empty:
                st.caption("No data.")
                continue
            if sid == "INDPRO":
                full = series[sid]
                sr = (full / full.shift(12) - 1).dropna() * 100
                sr = sr[sr.index >= sr.index.max() - pd.Timedelta(days=3653)]
            fig = go.Figure(go.Scatter(x=sr.index, y=sr.values, line=dict(width=1.4)))
            if sid in ("T10Y2Y", "INDPRO"):
                fig.add_hline(y=0, line_dash="dot", line_width=1)
            fig.update_layout(height=260, margin=dict(l=10, r=10, t=10, b=10), showlegend=False,
                              yaxis_ticksuffix="%")
            st.plotly_chart(fig, width="stretch")
            st.caption(("Year-on-year change. " if sid == "INDPRO" else "") + f"Source: FRED {sid}.")
