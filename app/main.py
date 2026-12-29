"""Streamlit entry point: `streamlit run app/main.py` from the project root."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

from app.state import auto_update_on_open, get_runner  # noqa: E402
from app.ui import alerts_panel, status_bar  # noqa: E402

st.set_page_config(page_title="Stock Research", page_icon=":material/monitoring:", layout="wide")

get_runner()
auto_update_on_open()

VIEWS = ROOT / "app" / "views"
pages = [
    st.Page(str(VIEWS / "watchlist.py"), title="Watchlist", icon=":material/list:", default=True),
    st.Page(str(VIEWS / "portfolio.py"), title="Portfolio", icon=":material/account_balance_wallet:",
            url_path="portfolio"),
    st.Page(str(VIEWS / "currencies.py"), title="Currencies", icon=":material/currency_exchange:",
            url_path="currencies"),
    st.Page(str(VIEWS / "ticker.py"), title="Ticker detail", icon=":material/candlestick_chart:",
            url_path="ticker"),
    st.Page(str(VIEWS / "signals.py"), title="Signals", icon=":material/insights:", url_path="signals"),
    st.Page(str(VIEWS / "industries.py"), title="Industries", icon=":material/factory:", url_path="industries"),
    st.Page(str(VIEWS / "gems.py"), title="Hidden gems", icon=":material/diamond:", url_path="gems"),
    st.Page(str(VIEWS / "ideas.py"), title="Ideas", icon=":material/lightbulb:", url_path="ideas"),
    st.Page(str(VIEWS / "trends.py"), title="Trends", icon=":material/trending_up:", url_path="trends"),
    st.Page(str(VIEWS / "economy.py"), title="Economy", icon=":material/public:", url_path="economy"),
    st.Page(str(VIEWS / "forecasts.py"), title="Forecasts", icon=":material/query_stats:", url_path="forecasts"),
    st.Page(str(VIEWS / "backtest.py"), title="Backtest", icon=":material/history:", url_path="backtest"),
    st.Page(str(VIEWS / "smart_money.py"), title="Smart money", icon=":material/account_balance:",
            url_path="smart-money"),
    st.Page(str(VIEWS / "feed.py"), title="Feed", icon=":material/feed:", url_path="feed"),
    st.Page(str(VIEWS / "journal.py"), title="Journal", icon=":material/edit_note:", url_path="journal"),
    st.Page(str(VIEWS / "settings.py"), title="Settings", icon=":material/settings:", url_path="settings"),
]
nav = st.navigation(pages)

with st.sidebar:
    st.toggle("Refresh page as tickers finish", value=True, key="live_refresh",
              help="While a job runs, reload the page each time a ticker completes so new data "
                   "appears progressively.")

status_bar()
alerts_panel()
nav.run()
