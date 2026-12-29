"""Backtest: replay a signal profile on stored history (v2 FR-46..FR-52, FR-57)."""
from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from sqlalchemy import delete, func, select

from analytics.backtest import LIMITATIONS, Params, default_benchmark, profile_defaults
from analytics.signals import GUARDRAILS, PROFILES
from app.state import busy, start_job, tickers
from config import load_settings
from db.models import BacktestRun, BacktestTrade, PriceDaily, Ticker, utcnow
from db.session import session_scope
from ingestion.universe import UNIVERSES, universe_symbols
from providers.markets import market_for_symbol, normalize_symbol

settings = load_settings()
bt_cfg = settings.get("backtest") or {}
is_busy = busy()

st.title("Backtest")
st.caption("Replays a signal profile on stored history with the same rules as the Signals page, deciding only "
           "with data that was available on each day. Past results don't predict future ones, and backtests "
           "flatter strategies (see the limitations under each result). Research aid, not financial advice.")

tab_new, tab_results = st.tabs(["New backtest", "Results"])

# ---------------------------------------------------------------- new run
with tab_new:
    mode = st.segmented_control("Mode", ["portfolio", "single"], default="portfolio", key="bt_mode",
                                format_func={"portfolio": "Portfolio of stocks", "single": "One stock"}.get) or "portfolio"
    profile = st.segmented_control("Strategy (signal profile)", list(PROFILES), default="long_term", key="bt_profile",
                                   format_func=lambda k: PROFILES[k].label) or "long_term"
    st.caption(f"**{PROFILES[profile].label}**: {PROFILES[profile].description}")
    dflt = profile_defaults(profile)

    if mode == "portfolio":
        c1, c2 = st.columns([2, 3])
        unis = c1.multiselect("Stocks from", list(UNIVERSES), default=["SP500"], format_func=UNIVERSES.get,
                              key="bt_unis")
        extra = c2.text_input("Extra symbols (comma-separated)", key="bt_extra", placeholder="e.g. D05.SI, 0700.HK")
        with session_scope() as s:
            symbols = universe_symbols(s, unis, include_benchmarks=False)
        symbols = sorted(set(symbols) | {normalize_symbol(x) for x in extra.split(",") if x.strip()})
    else:
        watch = [t.symbol for t in tickers()]
        one = st.text_input("Stock", value=watch[0] if watch else "", key="bt_one").strip()
        symbols = [normalize_symbol(one)] if one else []

    with session_scope() as s:
        first = s.scalar(select(func.min(PriceDaily.date)).where(PriceDaily.symbol.in_(symbols))) if symbols else None
        typical = s.execute(select(PriceDaily.symbol, func.min(PriceDaily.date)).where(PriceDaily.symbol.in_(symbols))
                            .group_by(PriceDaily.symbol)).all() if symbols else []
    starts = sorted(d for _, d in typical)
    # default start: when most stocks have a year of history behind them (indicators need it)
    median_start = starts[len(starts) // 2] if starts else date.today() - timedelta(days=5 * 365)
    default_start = min(date.today() - timedelta(days=365), median_start + timedelta(days=400))

    c = st.columns(4)
    start = c[0].date_input("From", value=default_start, min_value=first or date(2000, 1, 1),
                            max_value=date.today() - timedelta(days=30), key="bt_start")
    end = c[1].date_input("To", value=date.today(), max_value=date.today(), key="bt_end")
    rebalance = c[2].selectbox("Check signals", ["daily", "weekly", "monthly"],
                               index=["daily", "weekly", "monthly"].index("daily" if mode == "single" else dflt.get("rebalance", "monthly")),
                               key=f"bt_rebal_{mode}_{profile}")
    capital = c[3].number_input("Starting capital", 1000.0, 1e9, 100_000.0, step=10_000.0, key="bt_cap")
    c = st.columns(4)
    max_pos = 1 if mode == "single" else c[0].number_input("Max positions", 1, 50, 10, key="bt_maxpos")
    market = market_for_symbol(symbols[0]) if symbols else "US"
    cost_map = bt_cfg.get("cost_bps") or {}
    cost = c[1].number_input("Commission (bps per side)", 0.0, 200.0,
                             float(cost_map.get(market, 10) if isinstance(cost_map, dict) else cost_map),
                             key=f"bt_cost_{market}", help="1 bp = 0.01%. SG/HK defaults include stamp duty and fees.")
    slip = c[2].number_input("Slippage (bps per side)", 0.0, 200.0, float(bt_cfg.get("slippage_bps", 5)), key="bt_slip")
    cov = c[3].slider("Min data coverage", 0.0, 1.0, 0.5, 0.05, key="bt_cov",
                      help="Share of the profile's rules that must have data to act on a signal")
    c = st.columns(4)
    use_levels = c[0].toggle("Use the profile's stop and target", value=dflt.get("use_levels", False),
                             key=f"bt_lv_{profile}")
    hold = c[1].number_input("Time stop (days, 0 = none)", 0, 3650, int(dflt.get("max_hold_days", 0)),
                             key=f"bt_hold_{profile}")
    bench = c[2].text_input("Benchmark", value=default_benchmark(symbols) if symbols else "SPY", key="bt_bench")
    name = c[3].text_input("Name", value=f"{PROFILES[profile].label} · {mode} · {date.today():%d %b}", key="bt_name")
    st.caption(f"{len(symbols)} stocks. Signals are checked at each {rebalance[:-2] if rebalance != 'daily' else 'day'}'s "
               "close and orders fill at the next trading day's close. Buys fill empty slots with the highest-scoring "
               "buy signals (equal weight); positions are sold when the profile turns negative"
               + (", the stop or target is hit" if use_levels else "") + (f", or after {hold} days" if hold else "") + ".")

    if st.button("Run backtest", type="primary", icon=":material/play_arrow:", disabled=is_busy or not symbols):
        p = Params(profile=profile, symbols=symbols, start=start, end=end, rebalance=rebalance,
                   max_positions=int(max_pos), capital=float(capital), cost_bps=float(cost), slippage_bps=float(slip),
                   use_levels=bool(use_levels), max_hold_days=int(hold), min_coverage=float(cov),
                   benchmark=normalize_symbol(bench) if bench.strip() else None,
                   guardrails={**GUARDRAILS, **(settings.get("contrarian") or {})})
        with session_scope() as s:
            row = BacktestRun(name=name.strip() or "Backtest", mode=mode, profile=profile, params=p.as_dict(),
                              status="queued", created_at=utcnow())
            s.add(row)
            s.flush()
            run_id = row.id
        if start_job("backtest", run_id=run_id) is not None:
            st.session_state["bt_show"] = [run_id]
            st.toast("Backtest started; results appear under Results when it finishes.")
            st.rerun()

# ---------------------------------------------------------------- results
FMT_PCT = {"total_return", "cagr", "max_drawdown", "volatility", "win_rate", "avg_trade_return"}
LABELS = {"total_return": "Total return", "cagr": "CAGR", "max_drawdown": "Max drawdown", "volatility": "Volatility",
          "sharpe": "Sharpe", "win_rate": "Win rate", "avg_trade_return": "Avg trade", "avg_holding_days": "Avg days held",
          "turnover": "Turnover / yr", "trades": "Trades", "open_positions": "Still open", "final_value": "Final value"}


def fmt_metric(k: str, v) -> str:
    if v is None:
        return "–"
    if k in FMT_PCT:
        return f"{v * 100:+.1f}%" if k != "win_rate" else f"{v * 100:.0f}%"
    if k in ("sharpe", "turnover"):
        return f"{v:.2f}"
    if k == "final_value":
        return f"{v:,.0f}"
    return f"{v:.0f}" if isinstance(v, (int, float)) else str(v)


with tab_results:
    with session_scope() as s:
        runs = list(s.scalars(select(BacktestRun).order_by(BacktestRun.id.desc()).limit(200)))
    if not runs:
        st.info("No backtests yet. Set one up under **New backtest**.")
        st.stop()
    table = pd.DataFrame([{
        "id": r.id, "Name": r.name, "Strategy": PROFILES[r.profile].label if r.profile in PROFILES else r.profile,
        "Status": r.status, "Period": f"{r.params.get('start')} → {r.params.get('end')}",
        "Stocks": len(r.params.get("symbols") or []),
        "Total": (r.metrics or {}).get("total_return"), "CAGR": (r.metrics or {}).get("cagr"),
        "Max DD": (r.metrics or {}).get("max_drawdown"),
        "Benchmark": (r.benchmark_metrics or {}).get("total_return"), "Created": r.created_at} for r in runs])
    for col in ("Total", "CAGR", "Max DD", "Benchmark"):
        table[col] = table[col].astype(float) * 100
    ev = st.dataframe(table, hide_index=True, width="stretch", on_select="rerun", selection_mode="multi-row",
                      key="bt_runs", column_config={
                          "id": None,
                          "Total": st.column_config.NumberColumn(format="%+.1f%%"),
                          "CAGR": st.column_config.NumberColumn(format="%+.1f%%"),
                          "Max DD": st.column_config.NumberColumn(format="%.1f%%"),
                          "Benchmark": st.column_config.NumberColumn("Benchmark total", format="%+.1f%%"),
                          "Created": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm")})
    picked = [int(table.iloc[i]["id"]) for i in (ev.selection.rows if ev and ev.selection else [])]
    picked = picked or [x for x in st.session_state.get("bt_show", []) if x in set(table["id"])] or [runs[0].id]
    by_id = {r.id: r for r in runs}
    shown = [by_id[i] for i in picked if by_id[i].status == "done"]
    for i in picked:
        r = by_id[i]
        if r.status != "done":
            st.caption(f"**{r.name}**: {r.status}" + (f" ({r.message})" if r.message else ""))
    st.caption("Select one or more rows to compare runs.")

    if shown:
        # metrics comparison (FR-50)
        keys = ["total_return", "cagr", "max_drawdown", "volatility", "sharpe", "win_rate", "avg_trade_return",
                "avg_holding_days", "turnover", "trades", "open_positions", "final_value"]
        comp = {}
        for r in shown:
            comp[r.name] = {LABELS[k]: fmt_metric(k, (r.metrics or {}).get(k)) for k in keys}
            if r.benchmark_metrics:
                comp[f"Benchmark ({r.params.get('benchmark')}) for {r.name}" if len(shown) > 1
                     else f"Benchmark ({r.params.get('benchmark')})"] = {
                    LABELS[k]: fmt_metric(k, r.benchmark_metrics.get(k)) for k in keys if k in r.benchmark_metrics}
        st.dataframe(pd.DataFrame(comp), width="stretch")

        # equity curves
        fig = go.Figure()
        dd_fig = go.Figure()
        for r in shown:
            eq = pd.Series(r.equity["equity"], index=pd.to_datetime(r.equity["dates"]))
            fig.add_trace(go.Scatter(x=eq.index, y=eq / eq.iloc[0] * 100, name=r.name, line=dict(width=1.8)))
            dd_fig.add_trace(go.Scatter(x=eq.index, y=(eq / eq.cummax() - 1) * 100, name=r.name, fill="tozeroy",
                                        line=dict(width=1)))
            if r.equity.get("benchmark"):
                b = pd.Series(r.equity["benchmark"], index=eq.index)
                fig.add_trace(go.Scatter(x=b.index, y=b / b.iloc[0] * 100, name=f"{r.params.get('benchmark')}",
                                         line=dict(width=1.2, dash="dash")))
        fig.update_layout(height=400, margin=dict(l=10, r=10, t=10, b=10), hovermode="x unified",
                          yaxis_title="Growth of 100", legend=dict(orientation="h", y=1.08, x=0))
        st.plotly_chart(fig, width="stretch")
        dd_fig.update_layout(height=220, margin=dict(l=10, r=10, t=10, b=10), hovermode="x unified",
                             yaxis_ticksuffix="%", yaxis_title="Drawdown", showlegend=False)
        st.plotly_chart(dd_fig, width="stretch")

        r = shown[0]
        with session_scope() as s:
            trades = pd.DataFrame(s.execute(select(BacktestTrade.symbol, BacktestTrade.entry_date,
                                                   BacktestTrade.entry_price, BacktestTrade.exit_date,
                                                   BacktestTrade.exit_price, BacktestTrade.ret,
                                                   BacktestTrade.exit_reason, BacktestTrade.score)
                                            .where(BacktestTrade.run_id == r.id)
                                            .order_by(BacktestTrade.entry_date)).all(),
                                  columns=["Symbol", "Entry", "Entry price", "Exit", "Exit price", "Return", "Exit reason",
                                           "Score"])
            names = dict(s.execute(select(Ticker.symbol, Ticker.name)).all())

        # single-stock chart with entries and exits (FR-49)
        if r.mode == "single" and not trades.empty:
            from analytics.adjust import adjust
            from analytics.data import load_dividends, load_prices, load_splits

            sym = trades["Symbol"].iloc[0]
            p0 = date.fromisoformat(r.params["start"]) - timedelta(days=30)
            with session_scope() as s:
                adj = adjust(load_prices(s, sym, p0), load_dividends(s, sym), load_splits(s, sym))
            adj = adj[adj.index <= pd.Timestamp(r.params["end"])]
            cf = go.Figure(go.Scatter(x=adj.index, y=adj["split_close"], name=sym, line=dict(width=1.4)))
            cf.add_trace(go.Scatter(x=trades["Entry"], y=trades["Entry price"], mode="markers", name="Buy",
                                    marker=dict(symbol="triangle-up", size=11, color="green")))
            ex = trades[trades["Exit reason"] != "open"]
            cf.add_trace(go.Scatter(x=ex["Exit"], y=ex["Exit price"], mode="markers", name="Sell",
                                    text=ex["Exit reason"], marker=dict(symbol="triangle-down", size=11, color="red")))
            cf.update_layout(height=380, margin=dict(l=10, r=10, t=10, b=10), hovermode="x unified",
                             legend=dict(orientation="h", y=1.08, x=0))
            st.markdown(f"**{sym}: {PROFILES[r.profile].label} signals replayed**")
            st.plotly_chart(cf, width="stretch")

        st.markdown(f"**Trades: {r.name}**" + (" (first selected run)" if len(shown) > 1 else ""))
        if trades.empty:
            st.caption("No trades: no stock reached a buy signal with enough data in this period.")
        else:
            trades.insert(1, "Name", trades["Symbol"].map(names))
            trades["Return"] = trades["Return"] * 100
            st.dataframe(trades, hide_index=True, width="stretch", column_config={
                "Entry price": st.column_config.NumberColumn(format="%.2f", help="Split-adjusted close"),
                "Exit price": st.column_config.NumberColumn(format="%.2f"),
                "Return": st.column_config.NumberColumn(format="%+.1f%%", help="After costs, dividends included"),
                "Score": st.column_config.NumberColumn(format="%+.2f")})
            reasons = (r.metrics or {}).get("exit_reasons") or {}
            if reasons:
                st.caption("Exits: " + ", ".join(f"{k} {v}" for k, v in reasons.items()))

        with st.expander("Parameters and limitations", icon=":material/info:", expanded=False):
            st.markdown("**Limitations of this backtest**")
            for line in r.limitations or LIMITATIONS:
                st.markdown(f"- {line}")
            st.markdown("**Parameters**")
            st.json({k: v for k, v in r.params.items() if k != "symbols"} | {"stocks": len(r.params["symbols"])},
                    expanded=False)
            st.caption(r.message or "")

    st.divider()
    with st.popover("Delete selected runs", icon=":material/delete:", disabled=not picked):
        st.caption(f"Deletes {len(picked)} run(s) and their trades.")
        if st.button("Delete", type="primary", key="bt_del"):
            with session_scope() as s:
                s.execute(delete(BacktestTrade).where(BacktestTrade.run_id.in_(picked)))
                s.execute(delete(BacktestRun).where(BacktestRun.id.in_(picked), BacktestRun.status != "running"))
            st.session_state.pop("bt_show", None)
            st.rerun()
