"""Read helpers: load stored data for a ticker into pandas objects."""
from __future__ import annotations

from datetime import date

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from db.models import Fundamental


def _raw(s: Session, sql: str, params: tuple) -> list[tuple]:
    """Plain DB-API fetch: much faster than ORM rows for long price series (NFR-1)."""
    cur = s.connection().connection.dbapi_connection.cursor()
    try:
        return cur.execute(sql, params).fetchall()
    finally:
        cur.close()


def load_prices(s: Session, symbol: str, since: date | None = None) -> pd.DataFrame:
    rows = _raw(s, "SELECT date, open, high, low, close, volume FROM prices_daily "
                   "WHERE symbol = ? AND date >= ? ORDER BY date",
                (symbol, (since or date.min).isoformat()))
    df = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume"])
    df["date"] = pd.to_datetime(df["date"])
    df = df.set_index("date")
    return df.astype(float) if not df.empty else df


def _series(rows: list[tuple]) -> pd.Series:
    if not rows:
        return pd.Series(dtype=float)
    return pd.Series([r[1] for r in rows], index=pd.to_datetime([r[0] for r in rows]), dtype=float)


def load_dividends(s: Session, symbol: str, since: date | None = None) -> pd.Series:
    return _series(_raw(s, "SELECT ex_date, amount FROM dividends WHERE symbol = ? AND ex_date >= ? "
                           "ORDER BY ex_date", (symbol, (since or date.min).isoformat())))


def load_splits(s: Session, symbol: str, since: date | None = None) -> pd.Series:
    return _series(_raw(s, "SELECT date, ratio FROM splits WHERE symbol = ? AND date >= ? "
                           "ORDER BY date", (symbol, (since or date.min).isoformat())))


def load_fundamentals(s: Session, symbol: str, period_type: str | None = None) -> pd.DataFrame:
    q = select(Fundamental.period_end, Fundamental.period_type, Fundamental.metric,
               Fundamental.value, Fundamental.provider).where(Fundamental.symbol == symbol)
    if period_type:
        q = q.where(Fundamental.period_type == period_type)
    df = pd.DataFrame(s.execute(q).all(),
                      columns=["period_end", "period_type", "metric", "value", "provider"])
    if not df.empty:
        df["period_end"] = pd.to_datetime(df["period_end"])
    return df


def latest_snapshot(s: Session, symbol: str) -> dict[str, float]:
    df = load_fundamentals(s, symbol, "snapshot")
    if df.empty:
        return {}
    df = df.sort_values("period_end").groupby("metric").tail(1)
    return {m: v for m, v in zip(df["metric"], df["value"]) if v is not None}
