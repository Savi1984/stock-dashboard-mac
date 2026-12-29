"""Portfolio: stocks I own, recorded as buy/sell trades. The Watchlist stays for stocks I follow."""
from __future__ import annotations

from datetime import date

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from sqlalchemy import delete, select

from analytics.portfolio import (
    MISSING_FIELDS,
    benchmark_shadow,
    holdings,
    load_transactions,
    major_currency,
    value_history,
)
from analytics.signals import PROFILES
from app.state import (
    ICON,
    busy,
    cached_signals,
    data_version,
    ingestor,
    last_price_dates,
    level_alerts,
    load_targets,
    money,
    start_job,
    tickers,
)
from config import load_settings
from db.models import Ticker, Transaction, utcnow
from db.session import session_scope
from ingestion.service import MANUAL_EXCHANGE
from providers.base import ProviderError
from ingestion.universe import MARKET_BENCHMARKS
from providers.markets import MARKET_NAMES, OTHER_CURRENCY, market_for_symbol, normalize_symbol

settings = load_settings()
HOME = str(settings.get("base_currency") or "SGD").upper()
profile = settings.get("signal_profile") if settings.get("signal_profile") in PROFILES else "long_term"

st.title("Portfolio")
st.caption(f"Stocks you own. Totals in **{HOME}** (change in Settings), converted at the latest FX rate; "
           "each position's own figures are in its listing currency. Dividends are estimated from "
           "shares held on each ex-date (gross, before withholding tax).")

# ---------------------------------------------------------------- record a trade
ts = tickers()
watch = [t.symbol for t in ts]
with session_scope() as s:
    # stocks entered by hand (delisted/acquired: no price provider has them) plus anything else traded
    manual = {t.symbol: t for t in s.scalars(select(Ticker).where(Ticker.exchange == MANUAL_EXCHANGE))}
    traded = set(s.scalars(select(Transaction.symbol).distinct()))
    for t in manual.values():
        s.expunge(t)
others = sorted((set(manual) | traded) - set(watch))
known = watch + others
NEW = "➕ New symbol…"
with st.expander("Record a trade", icon=":material/add_shopping_cart:", expanded=not known):
    with st.form("trade", clear_on_submit=True):
        c = st.columns([2, 1, 1.4, 1.2, 1.2, 1])
        choice = c[0].selectbox("Ticker", known + [NEW], index=0 if known else None,
                                placeholder="Choose or add new")
        side = c[1].radio("Side", ["BUY", "SELL"], horizontal=False)
        trade_date = c[2].date_input("Trade date", value=None, max_value=date.today(), format="YYYY-MM-DD",
                                     help="Leave blank if you don't know it yet; today is used until you fill it in")
        qty = c[3].number_input("Quantity", min_value=0.0, step=1.0, format="%g")
        price = c[4].number_input("Price per share", min_value=0.0, format="%.4f", value=None,
                                  placeholder="unknown",
                                  help="In the listing's currency (e.g. USD for AAPL, CAD for RY.TO, SGD for "
                                       "D05.SI, LKR for JKH.N0000). Leave blank if unknown: the market close on "
                                       "the trade date is used until you fill it in.")
        fees = c[5].number_input("Fees", min_value=0.0, format="%.2f", value=None, placeholder="unknown",
                                 help="Leave blank if unknown (counted as 0 until you fill it in)")
        n = st.columns([2, 4])
        new_sym = n[0].text_input("New symbol (if not listed above)",
                                  placeholder="e.g. RY.TO, O39.SI, 0700.HK, JKH.N0000")
        note = n[1].text_input("Note", placeholder="optional")
        m = st.columns([2.2, 2, 1, 1.4], vertical_alignment="bottom")
        is_manual = m[0].checkbox("Not quoted any more (delisted / acquired)",
                                  help="Adds the new symbol without checking it with the price provider, e.g. DVAX. "
                                       "It stays off the watchlist and you set its price by hand below.")
        man_name = m[1].text_input("Company name", placeholder="e.g. Dynavax Technologies")
        man_ccy = m[2].text_input("Currency", value="USD", max_chars=3)
        man_price = m[3].number_input("Current price (optional)", min_value=0.0, format="%.4f",
                                      help="Last traded or takeover price, used to value the position")
        submitted = st.form_submit_button("Save trade", type="primary")

    if submitted:
        sym = (normalize_symbol(new_sym) if (choice in (None, NEW) or new_sym.strip()) else choice)
        if not sym:
            st.error("Choose a ticker or type a new symbol.")
        elif not qty or qty <= 0:
            st.error("Quantity must be greater than zero.")
        elif price is not None and price <= 0:
            st.error("Price must be greater than zero (or leave it blank if unknown).")
        else:
            ok = True
            with session_scope() as s:
                stored = s.get(Ticker, sym)
                stored_manual = bool(stored and stored.exchange == MANUAL_EXCHANGE)
                stored_watch = bool(stored and stored.on_watchlist)
            if is_manual and not stored_watch:
                try:
                    ingestor().add_manual_ticker(sym, man_name, man_ccy, man_price or None)
                except ValueError as exc:
                    st.error(str(exc))
                    ok = False
            elif stored_manual and man_price:
                ingestor().set_manual_price(sym, man_price)
            elif not stored_watch and not stored_manual:
                with st.spinner(f"Validating {sym} and adding it to the watchlist…"):
                    try:
                        ingestor().add_ticker(sym)
                    except (ValueError, ProviderError) as exc:
                        st.error(f"{exc}. If the stock was delisted or acquired, tick **Not quoted any more** "
                                 "and save the trade again.")
                        ok = False
                if ok and start_job("backfill", [sym]) is None:
                    st.info(f"{sym} added; its history loads on the next Update.")
            if ok:
                missing = [f for f, v in (("date", trade_date), ("price", price), ("fees", fees)) if v is None]
                with session_scope() as s:
                    t = s.get(Ticker, sym)
                    s.add(Transaction(symbol=sym, trade_date=trade_date or date.today(), side=side,
                                      quantity=float(qty), price=float(price or 0.0), fees=float(fees or 0.0),
                                      currency=t.currency if t else None, note=note.strip() or None,
                                      created_at=utcnow(), missing_details=",".join(missing) or None))
                st.toast(f"Recorded {side} {qty:g} {sym}" + (f" @ {price:g}" if price else "")
                         + (f" (fill in {', '.join(missing)} later under Trades)" if missing else ""))
                st.rerun()

if manual:
    with st.expander(f"Manual prices ({len(manual)} stock(s) not quoted any more)", icon=":material/edit_note:"):
        st.caption("These stocks are no longer listed with the price provider, so their value uses the price you "
                   "enter here (e.g. the last traded or takeover price). When the stock is paid out, record a "
                   "SELL at that price to close the position.")
        lp = last_price_dates()
        st.dataframe(pd.DataFrame([{"Ticker": t.symbol, "Name": t.name, "Ccy": t.currency,
                                    "Price as of": lp.get(t.symbol)} for t in manual.values()]),
                     hide_index=True, width="stretch")
        with st.form("manual_price", clear_on_submit=True):
            f = st.columns([1.5, 1.2, 1.2, 0.8], vertical_alignment="bottom")
            mp_sym = f[0].selectbox("Stock", list(manual))
            mp_price = f[1].number_input("Price", min_value=0.0, format="%.4f")
            mp_date = f[2].date_input("As of", value=date.today(), max_value=date.today())
            if f[3].form_submit_button("Set price", type="primary") and mp_sym:
                try:
                    ingestor().set_manual_price(mp_sym, mp_price, mp_date)
                except ValueError as exc:
                    st.error(str(exc))
                else:
                    st.rerun()

with session_scope() as s:
    hs = holdings(s, HOME)
    tx_all = load_transactions(s)
if not hs:
    st.info("No trades recorded yet. Use **Record a trade** above. Stocks you only follow stay on the Watchlist.")
    st.stop()

# ---------------------------------------------------------------- markets (one tab per exchange)
# tab key -> (label, markets in it, currency its totals are shown in)
GROUPS = {
    "US": ("🇺🇸 US", ("US",), "USD"),
    "CA": ("🇨🇦 Canada", ("TSX", "TSXV"), "CAD"),
    "SG": ("🇸🇬 Singapore", ("SGX",), "SGD"),
    "HK": ("🇭🇰 Hong Kong", ("HKEX",), "HKD"),
    "LK": ("🇱🇰 Sri Lanka", ("CSE",), "LKR"),
}
FLAGS = {"LSE": "🇬🇧", "XETRA": "🇩🇪", "EPA": "🇫🇷", "AEX": "🇳🇱", "SIX": "🇨🇭", "ASX": "🇦🇺", "TSE": "🇯🇵",
         "NSE": "🇮🇳", "BSE": "🇮🇳", "BURSA": "🇲🇾", "IDX": "🇮🇩", "SET": "🇹🇭", "SSE": "🇨🇳", "SZSE": "🇨🇳",
         "KRX": "🇰🇷", "TWSE": "🇹🇼"}


def group_of(symbol: str) -> str:
    m = market_for_symbol(symbol)
    return next((k for k, g in GROUPS.items() if m in g[1]), m)


def group_info(key: str, members: list) -> tuple[str, str, str | None]:
    """(tab label, currency for its totals, benchmark symbol or None)."""
    if key in GROUPS:
        label, mkts, ccy = GROUPS[key]
        return label, ccy, MARKET_BENCHMARKS.get(mkts[0])
    ccys = [major_currency(h.currency)[0] for h in members if h.currency]
    ccy = OTHER_CURRENCY.get(key) or (max(set(ccys), key=ccys.count) if ccys else HOME)
    return f"{FLAGS.get(key, '🌐')} {MARKET_NAMES.get(key, key)}", ccy, None


by_group: dict[str, list] = {}
for h in hs:
    by_group.setdefault(group_of(h.symbol), []).append(h)
order = [k for k in GROUPS if k in by_group] + sorted(k for k in by_group if k not in GROUPS)
info = {k: group_info(k, by_group[k]) for k in order}
with session_scope() as s:  # each market's positions valued in its own currency
    local = {k: holdings(s, info[k][1], symbols=[h.symbol for h in by_group[k]]) for k in order}

open_h = [h for h in hs if h.quantity > 0]
last_dates = last_price_dates()
by_sym = {t.symbol: t for t in ts}
targets = load_targets()


# ---------------------------------------------------------------- building blocks
def totals(hlist: list) -> dict:
    """Totals of positions converted with each one's FX rate (into the currency they were loaded in)."""
    def tot(fn) -> float:
        return sum(v for v in (fn(h) for h in hlist) if v is not None)
    return {
        "mv": tot(lambda h: h.home(h.market_value) if h.quantity else 0),
        "cost": tot(lambda h: h.home(h.cost_basis) if h.quantity else 0),
        "unreal": tot(lambda h: h.home(h.unrealized) if h.quantity else 0),
        "realized": tot(lambda h: h.home(h.realized)),
        "divs": tot(lambda h: h.home(h.dividends)),
        "day": tot(lambda h: h.home(h.quantity * (h.price - h.prev_close))
                   if h.quantity and h.price and h.prev_close else 0),
    }


def show_metrics(hlist: list, ccy: str) -> float:
    t = totals(hlist)
    m = st.columns(6)
    m[0].metric("Market value", money(t["mv"], ccy, 0))
    m[1].metric("Cost of holdings", money(t["cost"], ccy, 0))
    m[2].metric("Unrealised P/L", money(t["unreal"], ccy, 0),
                f"{t['unreal'] / t['cost'] * 100:+.2f}%" if t["cost"] else None)
    m[3].metric("Realised P/L", money(t["realized"], ccy, 0))
    m[4].metric("Dividends (est.)", money(t["divs"], ccy, 0))
    m[5].metric("Today", money(t["day"], ccy, 0),
                f"{t['day'] / (t['mv'] - t['day']) * 100:+.2f}%" if t["mv"] - t["day"] else None)
    return t["mv"]


def fx_warning(hlist: list, ccy: str, key: str) -> None:
    missing = sorted({major_currency(h.currency)[0] for h in hlist if h.fx is None and h.currency})
    if missing:
        c1, c2 = st.columns([5, 1], vertical_alignment="center")
        c1.warning(f"No {', '.join(missing)}→{ccy} exchange rates yet, so those positions are left out of "
                   f"the {ccy} totals.")
        if c2.button("Update FX rates", disabled=busy(), key=f"fx_{key}"):
            if start_job("fx") is not None:
                st.rerun()


def holdings_table(hlist: list, ccy: str, mv: float, with_market: bool) -> None:
    rows = []
    for h in [x for x in hlist if x.quantity > 0]:
        t = by_sym.get(h.symbol)
        sig = cached_signals(h.symbol, data_version(t, last_dates.get(h.symbol))) if t else None
        a = sig[profile] if sig else None
        row = {"Ticker": h.symbol, "Name": h.name}
        if with_market:
            row["Market"] = info[group_of(h.symbol)][0]
        row.update({
            "Ccy": h.currency, "Qty": h.quantity, "Avg cost": h.avg_cost, "Price": h.price,
            "Value": h.market_value, "Unrealised": h.unrealized, "Unrealised %": (h.unrealized_pct or 0) * 100,
            "Today %": ((h.price / h.prev_close - 1) * 100) if h.price and h.prev_close else None,
            "Dividends": h.dividends, f"Value {ccy}": h.home(h.market_value),
            "Weight": (h.home(h.market_value) or 0) / mv if mv else None,
            "Signal": f"{ICON[a['stance']]} {a['verdict']}" if a else "",
            "Alerts": " ".join(level_alerts(h.price, targets.get(h.symbol))),
        })
        rows.append(row)
    if not rows:
        st.caption("No open positions.")
        return
    st.dataframe(
        pd.DataFrame(rows), hide_index=True, width="stretch",
        column_config={
            "Qty": st.column_config.NumberColumn(format="%g"),
            "Avg cost": st.column_config.NumberColumn(format="%.3f"),
            "Price": st.column_config.NumberColumn(format="%.3f"),
            "Value": st.column_config.NumberColumn(format="%,.2f", help="In the listing currency (Ccy)"),
            "Unrealised": st.column_config.NumberColumn(format="%,.2f", help="In the listing currency (Ccy)"),
            "Unrealised %": st.column_config.NumberColumn(format="%+.2f%%"),
            "Today %": st.column_config.NumberColumn(format="%+.2f%%"),
            "Dividends": st.column_config.NumberColumn(format="%,.2f", help="Estimated gross, listing currency"),
            f"Value {ccy}": st.column_config.NumberColumn(format="%,.0f"),
            "Weight": st.column_config.ProgressColumn(min_value=0.0, max_value=1.0, format="percent"),
        },
    )


def closed_table(hlist: list, ccy: str) -> None:
    closed = [h for h in hlist if h.quantity == 0]
    if closed:
        with st.expander(f"Closed positions ({len(closed)})"):
            st.dataframe(pd.DataFrame([{
                "Ticker": h.symbol, "Name": h.name, "Ccy": h.currency, "Realised P/L": h.realized,
                "Dividends": h.dividends, "Fees": h.fees, f"Total {ccy}": h.home(h.realized + h.dividends),
            } for h in closed]), hide_index=True, width="stretch")


def charts(hlist: list, ccy: str, bench: str | None, key: str, with_market: bool) -> None:
    c1, c2 = st.columns([2, 3])
    with c1:
        opts = (["Market"] if with_market else []) + ["Holding", "Sector", "Currency"]
        by = st.radio("Allocation by", opts, horizontal=True, key=f"alloc_{key}")
        alloc = pd.DataFrame([{"Market": info[group_of(h.symbol)][0], "Holding": h.symbol,
                               "Sector": h.sector or "Unknown", "Currency": h.currency or "?",
                               "value": h.home(h.market_value)} for h in hlist if h.quantity > 0])
        alloc = alloc.dropna(subset=["value"]) if not alloc.empty else alloc
        if not alloc.empty:
            fig = px.pie(alloc.groupby(by, as_index=False)["value"].sum(), names=by, values="value", hole=0.5)
            fig.update_layout(height=320, margin=dict(l=10, r=10, t=10, b=10), showlegend=True)
            st.plotly_chart(fig, width="stretch", key=f"pie_{key}")
    with c2:
        syms = [h.symbol for h in hlist]
        with session_scope() as s:
            hist = value_history(s, ccy, symbols=syms)
            shadow = benchmark_shadow(s, ccy, bench, symbols=syms) if bench else pd.Series(dtype=float)
        if hist.empty:
            st.caption("No price history yet for these positions.")
            return
        rng = st.radio("Period", ["3M", "1Y", "3Y", "All"], index=1, horizontal=True, key=f"rng_{key}")
        if rng != "All":
            days = {"3M": 91, "1Y": 365, "3Y": 1095}[rng]
            cut = hist.index[-1] - pd.Timedelta(days=days)
            hist = hist[hist.index >= cut]
            if not shadow.empty:
                shadow = shadow[shadow.index >= cut]
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=hist.index, y=hist["value"], name="Market value", line=dict(width=1.8)))
        fig.add_trace(go.Scatter(x=hist.index, y=hist["invested"], name="Net invested",
                                 line=dict(width=1, dash="dash"), line_shape="hv"))
        if not shadow.empty:
            fig.add_trace(go.Scatter(x=shadow.index, y=shadow.values, name=f"Same money in {bench}",
                                     line=dict(width=1.2, dash="dot")))
        fig.update_layout(height=320, margin=dict(l=10, r=10, t=30, b=10), hovermode="x unified",
                          legend=dict(orientation="h", y=1.1, x=0), yaxis_title=ccy)
        st.plotly_chart(fig, width="stretch", key=f"hist_{key}")
        if bench and not shadow.empty:
            st.caption(f"Dotted line: what your buys and sells would be worth had the same money gone into "
                       f"the benchmark ({bench}, dividends reinvested) on the same days.")
        elif bench:
            st.caption(f"Benchmark {bench} has no stored prices yet; it loads with the daily run.")


def _changed(a, b) -> bool:
    if (a is None or (isinstance(a, float) and pd.isna(a))) and (b is None or (isinstance(b, float) and pd.isna(b))):
        return False
    return a != b


EDIT_COLS = ["symbol", "trade_date", "side", "quantity", "price", "fees", "note", "missing"]
FIELD_COL = {"date": "trade_date", "price": "price", "fees": "fees"}  # missing-detail tag -> column


def _tags(v) -> list[str]:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return []
    items = v.split(",") if isinstance(v, str) else list(v)
    return [x for x in MISSING_FIELDS if x in items]


def trades_editor(tx: pd.DataFrame, key: str) -> None:
    st.markdown("**Trades**")
    if tx.empty:
        st.caption("No trades.")
        return
    st.caption("Edit any cell to correct a trade, or tick **Delete** to remove it, then click **Save changes**.")
    tx_view = tx.sort_values(["trade_date", "id"], ascending=False).reset_index(drop=True)
    tx_view.insert(0, "delete", False)
    tx_view["missing"] = tx_view["missing"].map(_tags)
    ver_key = f"tx_ver_{key}"
    ver = st.session_state.setdefault(ver_key, 0)
    edited = st.data_editor(
        tx_view, hide_index=True, width="stretch", num_rows="fixed", key=f"tx_editor_{key}_{ver}",
        disabled=["currency"],
        column_config={
            "id": None,
            "delete": st.column_config.CheckboxColumn("Delete", width="small"),
            "symbol": st.column_config.SelectboxColumn("Ticker", options=sorted(set(known) | set(tx_all["symbol"])),
                                                       required=True),
            "trade_date": st.column_config.DateColumn("Date", max_value=date.today(), required=True),
            "side": st.column_config.SelectboxColumn("Side", options=["BUY", "SELL"], required=True),
            "quantity": st.column_config.NumberColumn("Quantity", min_value=0.0, format="%g", required=True),
            "price": st.column_config.NumberColumn("Price", min_value=0.0, format="%.4f", required=True),
            "fees": st.column_config.NumberColumn("Fees", min_value=0.0, format="%.2f"),
            "currency": st.column_config.TextColumn("Ccy"),
            "note": st.column_config.TextColumn("Note"),
            "missing": st.column_config.MultiselectColumn(
                "⚠ Still missing", options=list(MISSING_FIELDS),
                help="Details not known when the trade was recorded. A tag clears itself when you edit that "
                     "cell; remove it by hand if the value shown is already right (e.g. fees really were 0)."),
        },
    )
    to_delete = [int(r.id) for r in edited.itertuples() if r.delete]
    to_update = []
    for (_, new), (_, old) in zip(edited.iterrows(), tx_view.iterrows()):
        if new["delete"]:
            continue
        changed = {c for c in EDIT_COLS if c != "missing" and _changed(new[c], old[c])}
        tags_changed = _tags(new["missing"]) != _tags(old["missing"])
        if changed or tags_changed:
            # filling in a cell clears its tag (on top of any tags removed by hand)
            base = _tags(new["missing"]) if tags_changed else _tags(old["missing"])
            to_update.append((new, [f for f in base if FIELD_COL[f] not in changed]))
    pending = len(to_delete) + len(to_update)

    c1, c2, c3 = st.columns([1.3, 1, 4])
    if c1.button(f"Save changes ({pending})" if pending else "Save changes", type="primary", disabled=not pending,
                 icon=":material/save:", key=f"tx_save_{key}"):
        def valid(r, keep) -> bool:
            price_ok = "price" in keep or (r["price"] and r["price"] > 0)  # placeholder may be 0 before history
            return bool(r["quantity"] and r["quantity"] > 0 and price_ok)

        if not all(valid(r, keep) for r, keep in to_update):
            st.error("Quantity and price must be greater than zero.")
        else:
            with session_scope() as s:
                if to_delete:
                    s.execute(delete(Transaction).where(Transaction.id.in_(to_delete)))
                for r, keep in to_update:
                    tr = s.get(Transaction, int(r["id"]))
                    if tr is None:
                        continue
                    if tr.symbol != r["symbol"]:
                        t = s.get(Ticker, r["symbol"])
                        tr.currency = t.currency if t else tr.currency
                    tr.symbol = r["symbol"]
                    tr.trade_date = pd.Timestamp(r["trade_date"]).date()
                    tr.side = r["side"]
                    tr.quantity = float(r["quantity"])
                    tr.price = float(r["price"])
                    tr.fees = 0.0 if r["fees"] is None or pd.isna(r["fees"]) else float(r["fees"])
                    tr.note = None if r["note"] is None or pd.isna(r["note"]) else (str(r["note"]).strip() or None)
                    tr.missing_details = ",".join(keep) or None
            st.session_state[ver_key] = ver + 1
            st.toast(f"Saved: {len(to_update)} edited, {len(to_delete)} deleted")
            st.rerun()
    if c2.button("Discard", disabled=not pending, key=f"tx_discard_{key}"):
        st.session_state[ver_key] = ver + 1
        st.rerun()
    c3.download_button("Export trades (CSV)", tx.drop(columns=["id"]).to_csv(index=False).encode("utf-8"),
                       file_name=f"trades-{key.lower()}-{date.today():%Y%m%d}.csv", mime="text/csv",
                       key=f"tx_export_{key}")


# ---------------------------------------------------------------- tabs
tabs = st.tabs(["🌐 All"] + [info[k][0] for k in order])

with tabs[0]:
    fx_warning(hs, HOME, "all")
    mv = show_metrics(hs, HOME)
    st.markdown("**By market**")
    summary = []
    for k in order:
        t_home, t_loc = totals(by_group[k]), totals(local[k])
        n_open = sum(1 for h in by_group[k] if h.quantity > 0)
        summary.append({"Market": info[k][0], "Positions": n_open, "Ccy": info[k][1],
                        "Value": t_loc["mv"], f"Value {HOME}": t_home["mv"],
                        "Unrealised %": t_home["unreal"] / t_home["cost"] * 100 if t_home["cost"] else None,
                        f"Unrealised {HOME}": t_home["unreal"], f"Realised {HOME}": t_home["realized"],
                        f"Dividends {HOME}": t_home["divs"], "Weight": t_home["mv"] / mv if mv else None})
    st.dataframe(pd.DataFrame(summary), hide_index=True, width="stretch", column_config={
        "Value": st.column_config.NumberColumn(format="%,.0f", help="In the market's own currency (Ccy)"),
        f"Value {HOME}": st.column_config.NumberColumn(format="%,.0f"),
        "Unrealised %": st.column_config.NumberColumn(format="%+.2f%%"),
        f"Unrealised {HOME}": st.column_config.NumberColumn(format="%,.0f"),
        f"Realised {HOME}": st.column_config.NumberColumn(format="%,.0f"),
        f"Dividends {HOME}": st.column_config.NumberColumn(format="%,.0f"),
        "Weight": st.column_config.ProgressColumn(min_value=0.0, max_value=1.0, format="percent"),
    })
    st.markdown("**Holdings**")
    st.caption(f"Signal column uses your **{PROFILES[profile].label}** profile (change it on the Signals page).")
    holdings_table(hs, HOME, mv, with_market=True)
    for h in hs:
        for w in h.warnings:
            st.warning(f"{h.symbol}: {w}")
    closed_table(hs, HOME)
    charts(hs, HOME, None, "all", with_market=True)
    trades_editor(tx_all, "ALL")

for k, tab in zip(order, tabs[1:]):
    label, ccy, bench = info[k]
    hl = local[k]
    with tab:
        st.caption(f"Totals in **{ccy}**, this market's currency, so exchange-rate moves are left out."
                   + (f" Compared with **{bench}**." if bench else ""))
        fx_warning(hl, ccy, k)
        mv_k = show_metrics(hl, ccy)
        holdings_table(hl, ccy, mv_k, with_market=False)
        closed_table(hl, ccy)
        charts(hl, ccy, bench, k, with_market=False)
        trades_editor(tx_all[tx_all["symbol"].isin([h.symbol for h in hl])], k)

# ---------------------------------------------------------------- exits and alerts (v2 FR-58..FR-62)
st.subheader("Exits and alerts")
from analytics.alerts import KIND_LABELS, RULE_TYPES, collect_conditions, suggested_exits  # noqa: E402
from db.models import Alert, ExitRule  # noqa: E402

c1, c2 = st.columns([3, 1], vertical_alignment="bottom")
exit_profile = c1.segmented_control("Suggested exits from", list(PROFILES), default=profile, key="exit_profile",
                                    format_func=lambda k: PROFILES[k].label) or profile
if c2.button("Check alerts now", icon=":material/notifications:", disabled=busy(),
             help="Alerts are also checked after every update and in the daily run"):
    if start_job("alerts") is not None:
        st.rerun()
ex_rows = []
for h in open_h:
    t = by_sym.get(h.symbol)
    sig = cached_signals(h.symbol, data_version(t, last_dates.get(h.symbol))) if t else None
    lv = suggested_exits(sig, exit_profile, h.price)
    row = {"Ticker": h.symbol, "Price": h.price}
    for label in ("Stop", "Target", "Sell above"):
        v = lv.get(label)
        row[label] = v[0] if v else None
        row[f"{label} %"] = v[1] * 100 if v else None
    ex_rows.append(row)
if ex_rows:
    st.dataframe(pd.DataFrame(ex_rows), hide_index=True, width="stretch", column_config={
        "Price": st.column_config.NumberColumn(format="%.3f"),
        **{k: st.column_config.NumberColumn(format="%.3f") for k in ("Stop", "Target", "Sell above")},
        **{f"{k} %": st.column_config.NumberColumn(f"{k} distance", format="%+.1f%%")
           for k in ("Stop", "Target", "Sell above")}})
    st.caption(f"Levels suggested by the {PROFILES[exit_profile].label} rules (ATR stop and target for trading "
               "profiles, P/E- or yield-based sell price for long-term ones, recovery target for contrarian), "
               "with the distance from today's price.")

with session_scope() as s:
    rules_ = list(s.scalars(select(ExitRule).order_by(ExitRule.symbol, ExitRule.id)))
    status = {c.key: c for c in collect_conditions(s)}
st.markdown("**My exit rules**")
if rules_:
    rule_rows = []
    for r in rules_:
        c = status.get(f"{r.symbol}|exit_{r.rule_type}|rule{r.id}")
        value = ("" if r.value is None else f"{r.value * 100:.0f}%" if r.rule_type == "trailing"
                 else f"{r.value:.0f} days" if r.rule_type == "time" else f"{r.value:g}")
        if r.rule_type == "signal":
            value = PROFILES[r.profile].label if r.profile in PROFILES else r.profile
        rule_rows.append({"id": r.id, "Ticker": r.symbol, "Rule": RULE_TYPES.get(r.rule_type, r.rule_type),
                          "Value": value,
                          "Status": ("🔔 triggered" if c.met else "watching") if c else "position closed",
                          "Now": c.message if c else ""})
    rdf = pd.DataFrame(rule_rows)
    rev = st.dataframe(rdf, hide_index=True, width="stretch", on_select="rerun", selection_mode="multi-row",
                       key="rules_tbl", column_config={"id": None, "Now": st.column_config.TextColumn(width="large")})
    rsel = [i for i in (rev.selection.rows if rev and rev.selection else []) if 0 <= i < len(rdf)]
    if st.button(f"Delete {len(rsel)} selected rule(s)", disabled=not rsel, icon=":material/delete:"):
        with session_scope() as s:
            s.execute(delete(ExitRule).where(ExitRule.id.in_([int(rdf.iloc[i]["id"]) for i in rsel])))
        st.rerun()
else:
    st.caption("No exit rules yet. Rules apply while you hold the stock and raise an alert when they trigger.")
with st.form("add_rule", clear_on_submit=True):
    f = st.columns([1.2, 1.6, 1.2, 1.6, 0.8], vertical_alignment="bottom")
    r_sym = f[0].selectbox("Position", [h.symbol for h in open_h], key="rule_sym")
    r_type = f[1].selectbox("Rule", list(RULE_TYPES), format_func=RULE_TYPES.get, key="rule_type")
    r_val = f[2].number_input("Value", min_value=0.0, format="%g", key="rule_val",
                              help="Price for target/stop, percent for a trailing stop (e.g. 10), days for a time stop")
    r_prof = f[3].selectbox("Profile (signal rule)", list(PROFILES), format_func=lambda k: PROFILES[k].label,
                            index=list(PROFILES).index(profile), key="rule_prof")
    if f[4].form_submit_button("Add", type="primary") and r_sym:
        if r_type != "signal" and r_val <= 0:
            st.error("Enter a value for this rule.")
        else:
            with session_scope() as s:
                s.add(ExitRule(symbol=r_sym, rule_type=r_type,
                               value=(r_val / 100 if r_type == "trailing" else r_val) if r_type != "signal" else None,
                               profile=r_prof if r_type == "signal" else None, active=True, created_at=utcnow()))
            st.rerun()

with st.expander("Alert history", icon=":material/history:"):
    with session_scope() as s:
        hist_alerts = list(s.scalars(select(Alert).order_by(Alert.id.desc()).limit(200)))
    if not hist_alerts:
        st.caption("No alerts yet. Save buy/sell/stop levels on the Signals page or add exit rules above.")
    else:
        st.dataframe(pd.DataFrame([{"When": a.price_date or a.created_at.date(), "Ticker": a.symbol,
                                    "Alert": KIND_LABELS.get(a.kind, a.kind), "Message": a.message,
                                    "State": a.state} for a in hist_alerts]),
                     hide_index=True, width="stretch",
                     column_config={"Message": st.column_config.TextColumn(width="large")})
