"""Ticker detail: chart, valuation, dividends, financials, news, notes (FR-18..FR-28)."""
from __future__ import annotations

import json

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots
from sqlalchemy import select

from analytics.adjust import adjust, split_adjusted_dividends
from analytics.data import load_dividends, load_fundamentals, load_prices, load_splits
from analytics.indicators import sma
from analytics.industries import latest_date, peer_context, peer_pe_median, valuation_frame
from analytics.valuation import dividend_yield_series, eps_fx, key_numbers, pe_series
from app.views.notes_common import render_notes
from app.state import busy, fmt_num, fmt_pct, is_stale, last_price_dates, start_job, tickers
from config import load_settings
from db.models import Digest, Filing, News, Note, NoteLink, SocialPost, Ticker, utcnow
from db.session import session_scope

ts = tickers()
default = st.session_state.get("ticker")
if default and default not in {t.symbol for t in ts}:
    # a screened stock opened from the Ideas page (not on the watchlist)
    with session_scope() as _s:
        extra = _s.get(Ticker, default)
    if extra is not None:
        ts = ts + [extra]
if not ts:
    st.info("Add a ticker on the Watchlist page first.")
    st.stop()

symbols = [t.symbol for t in ts]
sym = st.selectbox("Ticker", symbols, index=symbols.index(default) if default in symbols else 0,
                   format_func=lambda s: f"{s} · {next((t.name for t in ts if t.symbol == s), '') or ''}")
st.session_state["ticker"] = sym
t = next(x for x in ts if x.symbol == sym)
settings = load_settings()
is_busy = busy()



@st.cache_data(show_spinner="Computing industry P/E…", ttl=6 * 3600, max_entries=50)
def peer_median_cached(symbols: tuple[str, ...], snap: str) -> pd.Series:
    """`snap` (the latest industry snapshot date) invalidates the cache daily."""
    with session_scope() as s:
        return peer_pe_median(s, list(symbols))


with session_scope() as _s:
    latest_snap = latest_date(_s)


def small_chart(trace, ysuffix: str = "") -> go.Figure:
    fig = go.Figure(trace)
    fig.update_layout(height=300, margin=dict(l=10, r=10, t=10, b=10), showlegend=False,
                      hovermode="x unified", yaxis_ticksuffix=ysuffix)
    return fig


# ---------------------------------------------------------------- header
st.title(f"{t.name or sym}")
lp = last_price_dates().get(sym)
meta = [sym, t.exchange, t.currency, t.sector, t.industry,
        f"updated {t.last_updated_at:%Y-%m-%d %H:%M} UTC" if t.last_updated_at else "never updated"]
st.caption(" · ".join(m for m in meta if m) + ("  ·  :orange[stale]" if is_stale(lp, settings, t.market) else ""))
if not t.on_watchlist:
    c1, c2 = st.columns([1, 4], vertical_alignment="center")
    c2.caption("Screened stock, not on your watchlist: only prices and fundamentals are stored.")
    if c1.button("Add to watchlist", disabled=is_busy, icon=":material/add:"):
        from app.state import ingestor

        ingestor().add_ticker(sym)
        start_job("backfill", [sym])
        st.rerun()

with session_scope() as s:
    k = key_numbers(s, sym)
    prices = load_prices(s, sym)
    divs = load_dividends(s, sym)
    splits = load_splits(s, sym)
    fund = load_fundamentals(s, sym)
    fx = eps_fx(s, sym)

m = st.columns(6)
m[0].metric(f"Price ({t.currency or '?'})", fmt_num(k.price, 3), fmt_pct(k.change_1d) if k.change_1d is not None else None)
m[1].metric("1Y", fmt_pct(k.change_1y))
m[2].metric("P/E", "n/m" if k.pe_nm else fmt_num(k.pe, 1),
            help="Price / trailing 12-month EPS. n/m (not meaningful) when earnings are negative.")
m[3].metric("Dividend yield (TTM)", fmt_pct(k.dividend_yield).lstrip("+"))
m[4].metric(f"52w range ({t.currency or '?'})", f"{fmt_num(k.week52_low)} – {fmt_num(k.week52_high)}")
m[5].metric(f"Market cap ({t.currency or '?'})", fmt_num(k.market_cap))
m = st.columns(6)
m[0].metric("Forward P/E", fmt_num(k.forward_pe, 1), help="Price / analysts' EPS estimate for the next year")
m[1].metric("PEG", fmt_num(k.peg, 2),
            help="P/E divided by expected EPS growth in % (trailing to next-year estimate). Shown only "
                 "when growth is positive; below 1 is often read as cheap for the growth.")
m[2].metric("Expected EPS growth", fmt_pct(k.eps_growth_fwd))
m[3].metric("Earnings yield", fmt_pct(k.earnings_yield).lstrip("+"), help="Trailing EPS / price (inverse of P/E)")
m[4].metric("Price / book", fmt_num(k.price_to_book, 2))
m[5].metric(f"EPS TTM ({t.currency or '?'})", fmt_num(k.eps_ttm, 3),
            help="From reported results" + (f", converted from {t.financial_currency}" if fx is not None else ""))
if t.sector in ("Financials", "Real Estate"):
    st.caption(f"{t.sector}: P/E says less here. Banks and insurers are usually compared on price/book, "
               "REITs on dividend yield and price/book.")

from db.models import Alert  # noqa: E402

with session_scope() as s:
    sym_alerts = list(s.scalars(select(Alert).where(Alert.symbol == sym, Alert.state == "new")
                                .order_by(Alert.id.desc()).limit(10)))
if sym_alerts:
    st.warning("  \n".join(f"🔔 {a.message}" for a in sym_alerts))

with st.expander("Keywords for news and social search", icon=":material/tag:"):
    new_kw = st.text_input("Comma-separated. Use r/name to add a subreddit for this ticker.",
                           value=t.keywords or "", key=f"kw_{sym}")
    if st.button("Save keywords"):
        with session_scope() as s:
            s.get(Ticker, sym).keywords = new_kw.strip() or None
        st.toast("Keywords saved; used on the next update.")

tabs = st.tabs(["Chart", "Valuation", "Dividends", "Financials", "News", "Filings", "Social",
                "Notes", "Daily summary", "Smart money"])

# ---------------------------------------------------------------- chart
with tabs[0]:
    if prices.empty:
        st.info("No price data yet. It appears here as soon as the background job stores it.")
    else:
        adj = adjust(prices, divs, splits)
        c1, c2, c3 = st.columns([2, 2, 3])
        basis = c1.radio("Prices", ["Adjusted (total return)", "Split-adjusted", "Raw"], horizontal=False)
        style = c2.radio("Style", ["Line", "Candles"], horizontal=False)
        rng = c3.select_slider("Range", ["3M", "6M", "1Y", "3Y", "5Y", "10Y", "All"], value="1Y")
        col = {"Adjusted (total return)": "adj_close", "Split-adjusted": "split_close", "Raw": "close"}[basis]
        line = adj[col]
        ma50, ma200 = sma(line, 50), sma(line, 200)
        if rng != "All":
            n = {"3M": 91, "6M": 182, "1Y": 365, "3Y": 1095, "5Y": 1826, "10Y": 3652}[rng]
            start = adj.index[-1] - pd.Timedelta(days=n)
            view = adj.index >= start
        else:
            view = slice(None)
        a = adj[view]
        fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.78, 0.22],
                            vertical_spacing=0.03)
        if style == "Candles":
            scale = (line / adj["close"])[view]
            # The CSE publishes no daily open; draw those candles from the previous close
            opens = a["open"].fillna(a["close"].shift())
            fig.add_trace(go.Candlestick(x=a.index, open=opens * scale, high=a["high"] * scale,
                                         low=a["low"] * scale, close=a["close"] * scale, name=sym),
                          row=1, col=1)
        else:
            fig.add_trace(go.Scatter(x=a.index, y=line[view], name=sym, line=dict(width=1.6)), row=1, col=1)
        fig.add_trace(go.Scatter(x=a.index, y=ma50[view], name="SMA 50", line=dict(width=1, dash="dot")),
                      row=1, col=1)
        fig.add_trace(go.Scatter(x=a.index, y=ma200[view], name="SMA 200", line=dict(width=1, dash="dash")),
                      row=1, col=1)
        fig.add_trace(go.Bar(x=a.index, y=a["volume"], name="Volume", marker_line_width=0, opacity=0.5),
                      row=2, col=1)
        fig.update_layout(height=560, margin=dict(l=10, r=10, t=10, b=10), xaxis_rangeslider_visible=False,
                          legend=dict(orientation="h", y=1.02, x=0), hovermode="x unified")
        fig.update_yaxes(title_text=t.currency or "", row=1, col=1)
        st.plotly_chart(fig, width="stretch")
        st.caption("Raw prices are stored as traded; split and dividend adjustments are computed locally.")

# ---------------------------------------------------------------- valuation
with tabs[1]:
    if prices.empty:
        st.info("No price data yet.")
    else:
        adj = adjust(prices, divs, splits)
        pe = pe_series(adj, fund, fx).dropna()
        dy = dividend_yield_series(adj, divs, splits)
        with session_scope() as s:
            peers_ctx = peer_context(s, sym)
            peer_df = valuation_frame(s)
        group_syms = []
        if peers_ctx and not peer_df.empty:
            col = peers_ctx["level"]
            group_syms = sorted(peer_df[(peer_df["market"] == t.market) & (peer_df[col] == peers_ctx["group"])
                                        & (peer_df["symbol"] != sym)]["symbol"])
        c1, c2 = st.columns(2)
        with c1:
            st.markdown("**P/E (price / trailing 12-month EPS from reported results)**")
            if pe.empty:
                st.caption("Needs annual EPS from the fundamentals provider"
                           + (f" and {t.financial_currency}/{t.currency} FX rates (fetched with the next update)."
                              if fx is not None else "."))
            else:
                fig = small_chart(go.Scatter(x=pe.index, y=pe.values, name=f"{sym} P/E"))
                if len(pe) >= 250:
                    for q, label in ((0.3, "30th pct"), (0.8, "80th pct")):
                        fig.add_hline(y=float(pe.quantile(q)), line_dash="dot", line_width=1,
                                      annotation_text=f"{label} {pe.quantile(q):.1f}",
                                      annotation_position="top left")
                if len(group_syms) >= 3:
                    med = peer_median_cached(tuple(group_syms), str(latest_snap))
                    med = med[med.index >= pe.index[0]]
                    if not med.empty:
                        fig.add_trace(go.Scatter(x=med.index, y=med.values, name=f"{peers_ctx['group']} median",
                                                 line=dict(width=1.2, dash="dash")))
                        fig.update_layout(showlegend=True, legend=dict(orientation="h", y=1.1, x=0))
                st.plotly_chart(fig, width="stretch")
                st.caption("Dotted lines: 30th and 80th percentile of the stock's own P/E history."
                           + (f" Dashed: median P/E of {len(group_syms)} {peers_ctx['group']} peers "
                              f"({t.market}), weekly." if len(group_syms) >= 3 else ""))
        with c2:
            st.markdown("**Dividend yield (trailing 12 months)**")
            if dy.empty or not dy.any():
                st.caption("No dividends recorded.")
            else:
                st.plotly_chart(small_chart(go.Scatter(x=dy.index, y=dy.values * 100, name="Yield %"),
                                            ysuffix="%"), width="stretch")
        if group_syms:
            st.markdown(f"**Peers: {peers_ctx['group']} ({t.market}, {len(group_syms)} other stocks)**")
            pv = peer_df[peer_df["symbol"].isin(group_syms + [sym])].copy()
            pv["is_this"] = pv["symbol"] == sym
            pv = pv.sort_values(["is_this", "market_cap"], ascending=False)
            for c in ("dividend_yield", "ret_6m"):
                pv[c] = pv[c] * 100
            st.dataframe(pv[["symbol", "pe", "forward_pe", "peg", "price_to_book", "dividend_yield", "ret_6m",
                             "pe_pct_own", "market_cap"]], hide_index=True, width="stretch",
                         column_config={
                             "symbol": "Symbol", "pe": st.column_config.NumberColumn("P/E", format="%.1f"),
                             "forward_pe": st.column_config.NumberColumn("Fwd P/E", format="%.1f"),
                             "peg": st.column_config.NumberColumn("PEG", format="%.2f"),
                             "price_to_book": st.column_config.NumberColumn("P/B", format="%.2f"),
                             "dividend_yield": st.column_config.NumberColumn("Yield", format="%.2f%%"),
                             "ret_6m": st.column_config.NumberColumn("6M return", format="%.1f%%"),
                             "pe_pct_own": st.column_config.ProgressColumn(
                                 "P/E vs own history", min_value=0.0, max_value=1.0, format="percent",
                                 help="Percentile of today's P/E within the stock's own history"),
                             "market_cap": st.column_config.NumberColumn("Market cap", format="compact")})
            st.caption(f"First row is {sym}. Figures from the daily industry snapshot ({latest_snap}).")
        snap = fund[fund["period_type"] == "snapshot"] if not fund.empty else fund
        if not snap.empty:
            latest = snap.sort_values("period_end").groupby("metric").tail(1)
            st.markdown("**Latest ratios**")
            st.dataframe(latest[["metric", "value", "period_end", "provider"]].sort_values("metric"),
                         hide_index=True, width="stretch",
                         column_config={"period_end": st.column_config.DateColumn("as of")})

# ---------------------------------------------------------------- dividends
with tabs[2]:
    if divs.empty:
        st.info("No dividends recorded.")
    else:
        d = split_adjusted_dividends(divs, splits)
        yearly = d.groupby(d.index.year).sum()
        st.markdown("**Dividends per share by year (split-adjusted)**")
        st.plotly_chart(small_chart(go.Bar(x=yearly.index, y=yearly.values, name="Dividends")),
                        width="stretch")
        table = pd.DataFrame({"ex_date": divs.index.date, "raw amount": divs.values,
                              "split-adjusted": d.values}).sort_values("ex_date", ascending=False)
        st.dataframe(table, hide_index=True, width="stretch")
    if not splits.empty:
        st.markdown("**Splits**")
        st.dataframe(pd.DataFrame({"date": splits.index.date, "ratio": splits.values}),
                     hide_index=True)

# ---------------------------------------------------------------- financials
with tabs[3]:
    stmts = fund[fund["period_type"].isin(["annual", "quarterly"])] if not fund.empty else fund
    if stmts.empty:
        st.info("No financial statements stored.")
    else:
        c1, c2 = st.columns([1, 3])
        period = c1.radio("Period", ["annual", "quarterly"], horizontal=True)
        sub = stmts[stmts["period_type"] == period]
        pivot = sub.pivot_table(index="metric", columns="period_end", values="value", aggfunc="last")
        pivot = pivot[sorted(pivot.columns, reverse=True)]
        pivot.columns = [c.date().isoformat() for c in pivot.columns]
        key = ["Total Revenue", "Gross Profit", "Operating Income", "Net Income", "Diluted EPS",
               "EBITDA", "Free Cash Flow", "Operating Cash Flow", "Total Debt",
               "Stockholders Equity", "Cash And Cash Equivalents"]
        filt = c2.text_input("Filter metrics", placeholder="e.g. revenue, cash")
        if filt:
            pivot = pivot[pivot.index.str.contains(filt, case=False)]
        else:
            first = [m for m in key if m in pivot.index]
            pivot = pivot.loc[first + [m for m in pivot.index if m not in first]]
        st.dataframe(pivot, width="stretch", height=520)


# ---------------------------------------------------------------- items
def summarise_button(key: str) -> None:
    ai_cfg = settings.get("ai") or {}
    c1, c2 = st.columns([1, 3], vertical_alignment="center")
    if c1.button("Summarise recent news", key=key, disabled=is_busy, icon=":material/auto_awesome:"):
        if start_job("ai", [sym]) is not None:
            st.rerun()
    engine = ("Claude Code (your Pro plan, " + ai_cfg.get("claude_code_model", "haiku") + ")"
              if ai_cfg.get("backend") != "api" else f"Claude API ({ai_cfg.get('api_model')})")
    c2.caption(f"Items from the last {ai_cfg.get('recent_days', 7)} days not yet summarised · {engine} · "
               "settings under Settings > AI summaries")


def render_news() -> None:
    summarise_button("sum_news")
    view = st.radio("View", ["List", "Table"], horizontal=True, key="news_view", label_visibility="collapsed")
    if view == "Table":
        render_items(News, "news", "published_at", "headline", ["source", "summary"])
        return
    with session_scope() as s:
        rows = list(s.scalars(select(News).where(News.symbol == sym)
                              .order_by(News.published_at.desc().nulls_last()).limit(60)))
    if not rows:
        st.info("Nothing stored yet.")
        return
    for n in rows:
        with st.container(border=True):
            c1, c2 = st.columns([12, 1])
            c1.markdown(f"**[{n.headline}]({n.url})**  \n"
                        f":gray[{n.source or ''} · {n.published_at:%Y-%m-%d %H:%M} UTC]" if n.published_at
                        else f"**[{n.headline}]({n.url})**")
            star = c2.checkbox("★", value=n.important, key=f"star_news_{n.id}",
                               help="Keep beyond the retention window")
            if star != n.important:
                with session_scope() as s:
                    s.get(News, n.id).important = star
            if n.ai_summary:
                st.markdown(f"✨ {n.ai_summary}")
            elif n.summary:
                st.caption(n.summary[:500])


def render_items(model, item_type: str, date_col: str, title_col: str, extra: list[str]) -> None:
    with session_scope() as s:
        rows = list(s.scalars(select(model).where(model.symbol == sym)
                              .order_by(getattr(model, date_col).desc().nulls_last()).limit(200)))
    if not rows:
        st.info("Nothing stored yet.")
        return
    df = pd.DataFrame([{
        "id": r.id, "important": r.important, "date": getattr(r, date_col),
        "title": getattr(r, title_col), **{c: getattr(r, c) for c in extra},
        **({"summary": ("✨ " + r.ai_summary) if getattr(r, "ai_summary", None) else r.summary}
           if "summary" in extra else {}),
        "url": r.url, "provider": r.provider,
    } for r in rows])
    edited = st.data_editor(
        df, hide_index=True, width="stretch", key=f"ed_{item_type}_{sym}",
        disabled=[c for c in df.columns if c != "important"],
        column_config={
            "id": None,
            "important": st.column_config.CheckboxColumn("★", help="Important items are kept "
                                                         "beyond the retention window"),
            "date": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm"),
            "url": st.column_config.LinkColumn("link", display_text="open"),
            "sentiment": st.column_config.NumberColumn(format="%.0f"),
            "summary": st.column_config.TextColumn(width="large", help="✨ = AI summary of the full article"),
        },
    )
    changed = edited[edited["important"] != df["important"]]
    if not changed.empty:
        with session_scope() as s:
            for _, r in changed.iterrows():
                s.get(model, int(r["id"])).important = bool(r["important"])
        st.toast("Saved")


with tabs[4]:
    render_news()
with tabs[5]:
    from providers.registry import Registry

    if not Registry().providers_for("filings", t.market):
        st.info(f"No filings source is set up for {t.market} listings yet (see Settings > Data sources).")
    else:
        render_items(Filing, "filing", "filed_at", "title", ["type"])
with tabs[6]:
    render_items(SocialPost, "social", "posted_at", "text_excerpt", ["platform", "score", "sentiment"])

# ---------------------------------------------------------------- notes
with tabs[7]:
    with session_scope() as s:
        recent_news = list(s.scalars(select(News).where(News.symbol == sym)
                                     .order_by(News.published_at.desc().nulls_last()).limit(60)))
        recent_filings = list(s.scalars(select(Filing).where(Filing.symbol == sym)
                                        .order_by(Filing.filed_at.desc().nulls_last()).limit(60)))
    options = {f"news:{n.id}": f"📰 {n.published_at:%Y-%m-%d} {n.headline[:90]}" if n.published_at
               else f"📰 {n.headline[:90]}" for n in recent_news}
    options |= {f"filing:{f.id}": f"📄 {f.filed_at:%Y-%m-%d} {f.title[:90]}" if f.filed_at
                else f"📄 {f.title[:90]}" for f in recent_filings}
    with st.form(f"note_{sym}", clear_on_submit=True):
        body = st.text_area("New note", height=140, placeholder="Thesis, what changed, what to watch…")
        links = st.multiselect("Based on", list(options), format_func=options.get)
        if st.form_submit_button("Save note", type="primary") and body.strip():
            snap = k.as_dict()
            snap["saved_at"] = utcnow().isoformat(timespec="seconds")
            with session_scope() as s:
                note = Note(symbol=sym, body=body.strip(), created_at=utcnow(), snapshot=json.dumps(snap))
                s.add(note)
                s.flush()
                for key in links:
                    item_type, item_id = key.split(":")
                    s.add(NoteLink(note_id=note.id, item_type=item_type, item_id=int(item_id)))
            st.toast("Note saved with a snapshot of today's numbers.")

    render_notes([sym])

# ---------------------------------------------------------------- daily summary
with tabs[8]:
    summarise_button("sum_daily")
    with session_scope() as s:
        digests = list(s.scalars(select(Digest).where(Digest.symbol == sym)
                                 .order_by(Digest.digest_date.desc()).limit(30)))
    if not digests:
        st.info("No daily summaries yet. Click **Summarise recent news**, or turn on automatic summaries "
                "in Settings > AI summaries.")
    for d in digests:
        with st.expander(f"{d.digest_date:%A %d %b %Y}", expanded=d is digests[0]):
            st.markdown(d.body)
            st.caption(f"{d.model} · written {d.created_at:%Y-%m-%d %H:%M} UTC")

# ---------------------------------------------------------------- smart money
with tabs[9]:
    from datetime import date as _date, timedelta as _td

    from db.models import CongressTrade, InsiderTrade
    from ingestion.smart_money import fund_changes

    with session_scope() as s:
        changes = [c for c in fund_changes(s, sym) if c["symbol"] == sym]
        ins = list(s.scalars(select(InsiderTrade).where(InsiderTrade.symbol == sym,
                                                        InsiderTrade.trade_date >= _date.today() - _td(days=365))
                             .order_by(InsiderTrade.trade_date.desc()).limit(300)))
        cong = list(s.scalars(select(CongressTrade).where(CongressTrade.symbol == sym)
                              .order_by(CongressTrade.tx_date.desc()).limit(200)))
    st.markdown("**Famous investors (13F, latest quarter vs previous)**")
    if changes:
        st.dataframe(pd.DataFrame(changes)[["fund", "action", "shares", "prev_shares", "change_pct", "value",
                                            "weight", "period"]], hide_index=True, width="stretch",
                     column_config={"change_pct": st.column_config.NumberColumn("Change", format="percent"),
                                    "shares": st.column_config.NumberColumn(format="%,.0f"),
                                    "prev_shares": st.column_config.NumberColumn(format="%,.0f"),
                                    "value": st.column_config.NumberColumn("Value (USD)", format="%,.0f"),
                                    "weight": st.column_config.NumberColumn("Portfolio weight", format="percent")})
    else:
        st.caption("None of the tracked funds held this stock in their last two 13F filings.")
    st.markdown("**Insider transactions (last 12 months)**")
    if ins:
        st.dataframe(pd.DataFrame([{
            "date": r.trade_date, "insider": r.owner_name, "role": r.relationship,
            "type": {"P": "Buy", "S": "Sell", "A": "Award", "M": "Option exercise", "F": "Tax withholding",
                     "G": "Gift"}.get(r.code, r.code),
            "shares": r.shares, "price": r.price, "value": r.value, "filing": r.url} for r in ins]),
            hide_index=True, width="stretch", column_config={
                "shares": st.column_config.NumberColumn(format="%,.0f"),
                "value": st.column_config.NumberColumn("Value (USD)", format="%,.0f"),
                "filing": st.column_config.LinkColumn(display_text="SEC")})
    else:
        st.caption("No insider transactions stored (US-listed stocks only; loaded by the smart-money update).")
    st.markdown("**House members' trades**")
    if cong:
        st.dataframe(pd.DataFrame([{
            "date": r.tx_date, "member": r.member, "type": r.tx_type,
            "amount": f"${r.amount_min:,.0f} - ${r.amount_max:,.0f}" if r.amount_max else "",
            "owner": r.owner, "report": r.url} for r in cong]), hide_index=True, width="stretch",
            column_config={"report": st.column_config.LinkColumn(display_text="PDF")})
    else:
        st.caption("No House trades recorded for this stock.")
