"""Watchlist: add/remove tickers, data actions, sortable table (FR-1..FR-8, FR-27)."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from app.state import (
    busy,
    cached_key_numbers,
    data_version,
    ingestor,
    is_stale,
    last_price_dates,
    owned_quantities,
    start_job,
    tickers,
)
from config import load_settings
from db.session import export_copy
from providers.base import ProviderError

st.title("Watchlist")
st.caption("Stocks you follow. Stocks you own are recorded on the Portfolio page and appear here too.")
is_busy = busy()
settings = load_settings()

# ---------------------------------------------------------------- add ticker
SYMBOL_GUIDE = """
**How to type a symbol:** the code plus the exchange ending. Without an ending it is read as a US stock.

| Market | Ending | Examples |
|---|---|---|
| 🇺🇸 United States | *(none)* | `AAPL` Apple, `MSFT` Microsoft, `BRK-B` Berkshire (share classes use `-`) |
| 🇨🇦 Canada (TSX) | `.TO` | `RY.TO` Royal Bank, `SHOP.TO` Shopify, `BBD-B.TO` Bombardier (or `TSX:RY`) |
| 🇨🇦 Canada (TSX Venture) | `.V` | `CODE.V` (or `TSXV:CODE`) |
| 🇸🇬 Singapore (SGX) | `.SI` | `D05.SI` DBS, `Z74.SI` Singtel, `C38U.SI` CapitaLand ICT |
| 🇭🇰 Hong Kong (HKEX) | `.HK` | `0700.HK` Tencent, `0005.HK` HSBC (or just `700`) |
| 🇩🇪 Germany (Xetra) | `.DE` | `SAP.DE` SAP, `SIE.DE` Siemens |
| 🇫🇷 France (Paris) | `.PA` | `MC.PA` LVMH, `VLA.PA` Valneva |
| 🇳🇱 Netherlands (Amsterdam) | `.AS` | `ASML.AS` ASML |
| 🇨🇭 Switzerland (SIX) | `.SW` | `NESN.SW` Nestlé |
| 🇬🇧 United Kingdom (London) | `.L` | `HSBA.L` HSBC, `ULVR.L` Unilever |
| 🇱🇰 Sri Lanka (CSE) | `.N0000` | `JKH.N0000` John Keells (or `JKH CSE`) |

Not sure of a code? Search the company on finance.yahoo.com and copy the symbol it shows.
"""

with st.expander("Add ticker", icon=":material/add:", expanded=not tickers()):
    st.info(SYMBOL_GUIDE, icon=":material/info:")
    with st.form("add_ticker", clear_on_submit=True, border=False):
        c1, c2, c3 = st.columns([2, 4, 1], vertical_alignment="bottom")
        symbol = c1.text_input("Symbol", placeholder="AAPL, RY.TO, D05.SI, 0700.HK, SAP.DE, JKH.N0000",
                               help="Code plus exchange ending; see the table above")
        kws = c2.text_input("Keywords (optional)",
                            placeholder="company name, product, r/subreddit (comma-separated)")
        submitted = c3.form_submit_button("Add", type="primary", disabled=is_busy,
                                          width="stretch")
    if is_busy:
        st.caption("Adding is disabled while a job is running.")
    if submitted and symbol.strip():
        with st.spinner(f"Validating {symbol.upper()}…"):
            try:
                t = ingestor().add_ticker(symbol, kws)
            except (ValueError, ProviderError) as exc:
                st.error(str(exc))
            else:
                st.success(f"Added {t.symbol} ({t.name or 'name pending'}). Loading "
                           f"{settings.get('history_years', 10)} years of history in the background.")
                start_job("backfill", [t.symbol])
                st.session_state["watchlist_table_ver"] = st.session_state.get("watchlist_table_ver", 0) + 1
                st.rerun()

ts = tickers()
if not ts:
    st.info("Your watchlist is empty. Add a ticker above.")
    st.stop()

# ---------------------------------------------------------------- table
last_dates = last_price_dates()
owned = owned_quantities()
rows = []
for t in ts:
    lp = last_dates.get(t.symbol)
    k = cached_key_numbers(t.symbol, data_version(t, lp))
    rows.append({
        "Symbol": t.symbol,
        "Owned": owned.get(t.symbol) or None,
        "Name": t.name,
        "Exchange": t.exchange,
        "Currency": t.currency,
        "Sector": t.sector,
        "Industry": t.industry,
        "Price": k["price"],
        "1D": k["change_1d"],
        "1M": k["change_1m"],
        "YTD": k["change_ytd"],
        "1Y": k["change_1y"],
        "P/E": k["pe"],
        "Fwd P/E": k["forward_pe"],
        "PEG": k["peg"],
        "Div yield": k["dividend_yield"],
        "52w position": k["week52_pos"],
        "Last updated": t.last_updated_at,
        "Stale": "⚠ stale" if is_stale(lp, settings, t.market) else "",
    })
df = pd.DataFrame(rows)
for col in ("1D", "1M", "YTD", "1Y", "Div yield"):
    df[col] = df[col].astype(float) * 100

pct = lambda label: st.column_config.NumberColumn(label, format="%.2f%%")  # noqa: E731
event = st.dataframe(
    df,
    hide_index=True,
    width="stretch",
    on_select="rerun",
    selection_mode="single-row",
    key=f"watchlist_table_{st.session_state.get('watchlist_table_ver', 0)}",
    column_config={
        "Price": st.column_config.NumberColumn(format="%.3f", help="In the listing currency"),
        "Owned": st.column_config.NumberColumn(format="%g", help="Shares held (Portfolio page)"),
        "1D": pct("1D"), "1M": pct("1M"), "YTD": pct("YTD"), "1Y": pct("1Y"),
        "P/E": st.column_config.NumberColumn(format="%.1f", help="Trailing P/E. Blank when earnings are "
                                             "negative (not meaningful)."),
        "Fwd P/E": st.column_config.NumberColumn(format="%.1f", help="Price / analysts' next-year EPS"),
        "PEG": st.column_config.NumberColumn(format="%.2f", help="P/E divided by expected EPS growth (%). "
                                             "Below 1 is often read as cheap for the growth."),
        "Div yield": pct("Div yield"),
        "52w position": st.column_config.ProgressColumn(
            "52w position", min_value=0.0, max_value=1.0, format="percent",
            help="Where the price sits between its 52-week low (0%) and high (100%)"),
        "Last updated": st.column_config.DatetimeColumn(format="YYYY-MM-DD HH:mm", help="UTC"),
    },
)
st.caption("Click a column header to sort. Select a row for per-ticker actions. "
           "Prices in each listing's own currency.")

# ---------------------------------------------------------------- global actions
c1, c2, c3 = st.columns([1, 1, 4])
if c1.button("Update all", icon=":material/sync:", disabled=is_busy, type="primary"):
    if start_job("update_all") is not None:
        st.rerun()
if c2.button("Export database", icon=":material/backup:"):
    path = export_copy()
    st.session_state["export_path"] = str(path)
if st.session_state.get("export_path"):
    path = st.session_state["export_path"]
    c3.success(f"Saved {path}")
    with open(path, "rb") as f:
        c3.download_button("Download copy", f.read(), file_name=path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1],
                           mime="application/vnd.sqlite3")

# ---------------------------------------------------------------- per-ticker actions
selected = event.selection.rows if event and event.selection else []
# The table keeps its selected row number across reruns; after the watchlist shrinks (a ticker
# removed in the background) that number can point past the end, so ignore it.
if not selected or not 0 <= selected[0] < len(df):
    st.stop()
sym = df.iloc[selected[0]]["Symbol"]

st.subheader(f"{sym}")
if is_busy:
    st.caption("Data actions are disabled while a job is running.")
a1, a2, a3, a4 = st.columns(4)
if a1.button("Open detail", icon=":material/open_in_new:", width="stretch"):
    st.session_state["ticker"] = sym
    st.switch_page("views/ticker.py")
if a2.button("Update", icon=":material/sync:", disabled=is_busy, width="stretch",
             help="Fetch only data newer than what is stored"):
    if start_job("update", [sym]) is not None:
        st.rerun()
if a3.button("Full refresh", icon=":material/refresh:", disabled=is_busy, width="stretch",
             help="Re-fetch everything and overwrite stored prices and fundamentals"):
    if start_job("full_refresh", [sym]) is not None:
        st.rerun()

with a4.popover("Delete / remove", icon=":material/delete:", disabled=is_busy, width="stretch"):
    st.markdown("**Delete stored data**: prices, fundamentals, news, filings and social items.")
    del_notes = st.checkbox("Also delete my notes", key="del_notes")
    if st.button("Delete data", type="primary", key="do_delete"):
        if start_job("delete_data", [sym], include_notes=del_notes) is not None:
            st.rerun()
    st.divider()
    st.markdown("**Remove from watchlist**")
    held = owned.get(sym) or 0
    if held:
        st.caption(f"You hold {held:g} shares; sell them on the Portfolio page before removing.")
    keep = st.radio("Stored data and notes", ["Keep", "Delete"], horizontal=True, key="rm_keep")
    if st.button("Remove ticker", key="do_remove", disabled=bool(held)):
        if start_job("remove", [sym], delete_data=(keep == "Delete"), include_notes=True) is not None:
            # new table key = fresh, empty selection, so the old row number can't land on another ticker
            st.session_state["watchlist_table_ver"] = st.session_state.get("watchlist_table_ver", 0) + 1
            st.rerun()
