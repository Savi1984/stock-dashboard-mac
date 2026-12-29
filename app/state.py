"""Process-wide resources (cached across reruns) and small data helpers for the UI."""
from __future__ import annotations

from datetime import date, datetime

import numpy as np
import pandas as pd
import streamlit as st
from sqlalchemy import func, select

from analytics.valuation import key_numbers
from config import load_settings
from config.logs import setup_logging
from db.models import PriceDaily, Target, Ticker, utcnow
from db.session import migrate, session_scope
from ingestion.jobs import JobBusy, JobRunner
from ingestion.service import Ingestor


@st.cache_resource
def _bootstrap() -> bool:
    setup_logging()
    migrate()
    return True


@st.cache_resource
def get_runner() -> JobRunner:
    _bootstrap()
    return JobRunner()


def ingestor() -> Ingestor:
    """Fresh ingestor so config edits apply immediately."""
    return Ingestor()


def busy() -> bool:
    return get_runner().is_running()


def start_job(job_type: str, symbols: list[str] | None = None, **params) -> int | None:
    try:
        job_id = get_runner().start(job_type, symbols, **params)
    except JobBusy:
        st.warning("Another job is running. Wait for it to finish or cancel it.")
        return None
    st.session_state["_job_running"] = True
    return job_id


def tickers() -> list[Ticker]:
    with session_scope() as s:
        return list(s.scalars(select(Ticker).where(Ticker.on_watchlist.is_(True)).order_by(Ticker.symbol)))


def last_price_dates() -> dict[str, date]:
    with session_scope() as s:
        rows = s.execute(select(PriceDaily.symbol, func.max(PriceDaily.date))
                         .group_by(PriceDaily.symbol)).all()
    return {sym: d for sym, d in rows}


def is_stale(last_price: date | None, settings: dict | None = None, market: str = "US") -> bool:
    """Stale when more than N trading days separate the last bar from today (FR-3), counting
    weekdays that are not holidays on the stock's exchange (FR-45)."""
    from providers.markets import market_holidays

    if last_price is None:
        return True
    n = int((settings or load_settings()).get("stale_after_days", 1))
    today = date.today()
    return int(np.busday_count(last_price, today, holidays=market_holidays(market, last_price, today))) > n


@st.cache_data(show_spinner=False, max_entries=500)
def cached_key_numbers(symbol: str, version: str) -> dict:
    """`version` changes whenever the ticker's data changes, invalidating the cache."""
    with session_scope() as s:
        return key_numbers(s, symbol).as_dict()


def data_version(t: Ticker, last_price: date | None) -> str:
    return f"{t.last_updated_at}|{last_price}"


def auto_update_on_open() -> None:
    """FR-10: once per browser session, run Update all if data is more than a day old."""
    if st.session_state.get("_auto_update_checked"):
        return
    st.session_state["_auto_update_checked"] = True
    settings = load_settings()
    if settings.get("auto_daily_on_open") and not busy():
        from db.models import Job

        with session_scope() as s:
            last = s.scalar(select(Job.finished_at).where(Job.type == "daily", Job.status == "done")
                            .order_by(Job.id.desc()).limit(1))
        if last is None or (utcnow() - last).total_seconds() > 20 * 3600:
            if start_job("daily") is not None:
                st.toast("Starting the daily run (watchlist, universe, smart money, ideas).")
            return
    if not settings.get("auto_update_on_open"):
        return
    ts = tickers()
    if not ts or busy():
        return
    oldest = min((t.last_updated_at or datetime.min) for t in ts)
    if (utcnow() - oldest).total_seconds() > 86400:
        if start_job("update_all") is not None:
            st.toast("Data is more than a day old: running Update all.")


def fmt_pct(v) -> str:
    return "–" if v is None or pd.isna(v) else f"{v * 100:+.2f}%"


def fmt_num(v, digits: int = 2) -> str:
    if v is None or pd.isna(v):
        return "–"
    if abs(v) >= 1e9:
        return f"{v / 1e9:,.{digits}f}B"
    if abs(v) >= 1e6:
        return f"{v / 1e6:,.{digits}f}M"
    return f"{v:,.{digits}f}"


# ---------------------------------------------------------------- signals (shared by pages)
ICON = {1: "🟢", 0: "🟡", -1: "🔴"}


@st.cache_data(show_spinner=False, max_entries=500)
def cached_signals(symbol: str, version: str) -> dict | None:
    """Assessments for every profile; also logs verdict changes."""
    from analytics.signals import assessment_dict, evaluate, record_history

    with session_scope() as s:
        results = evaluate(s, symbol)
        if results is None:
            return None
        record_history(s, results)
        return {k: assessment_dict(a) for k, a in results.items()}


def load_targets() -> dict[str, Target]:
    with session_scope() as s:
        return {t.symbol: t for t in s.scalars(select(Target))}


def level_alerts(price: float | None, t: Target | None) -> list[str]:
    if price is None or t is None:
        return []
    out = []
    if t.stop_loss and price <= t.stop_loss:
        out.append(f"⛔ Stop-loss hit ({t.stop_loss:g})")
    if t.buy_below and price <= t.buy_below:
        out.append(f"🎯 At/below my buy price ({t.buy_below:g})")
    if t.sell_above and price >= t.sell_above:
        out.append(f"💰 At/above my sell price ({t.sell_above:g})")
    return out


def owned_quantities() -> dict[str, float]:
    """Current split-adjusted shares held per symbol (from recorded trades)."""
    from datetime import date as _date

    from analytics.data import load_splits
    from analytics.portfolio import build_position, load_transactions

    with session_scope() as s:
        tx = load_transactions(s)
        return {sym: build_position(sym, tr, load_splits(s, sym), _date.today()).quantity
                for sym, tr in tx.groupby("symbol")}


def money(v, ccy: str | None = None, digits: int = 2) -> str:
    if v is None or pd.isna(v):
        return "–"
    return f"{ccy + ' ' if ccy else ''}{v:,.{digits}f}"
