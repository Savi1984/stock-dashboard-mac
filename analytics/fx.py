"""Currencies page: watched pairs and the numbers shown for each (latest rate, changes, 52-week range)."""
from __future__ import annotations

from datetime import timedelta

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from db.models import FxRate, FxWatch

# Offered in the pickers; any other 3-letter code can be typed.
COMMON_CURRENCIES = ["SGD", "LKR", "USD", "EUR", "GBP", "HKD", "JPY", "CNY", "AUD", "NZD", "CAD", "CHF",
                     "INR", "MYR", "IDR", "THB", "PHP", "VND", "KRW", "TWD", "AED", "SAR", "SEK", "NOK", "DKK"]

# Calendar-day lookbacks; the rate on or before that day is the reference.
PERIODS = {"1D": 1, "1W": 7, "1M": 30, "3M": 91, "1Y": 365}


def watched_pairs(s: Session) -> list[tuple[str, str]]:
    return [(b, q) for b, q in s.execute(select(FxWatch.base, FxWatch.quote)
                                          .order_by(FxWatch.added_at, FxWatch.base))]


def load_rates(s: Session, base: str, quote: str) -> pd.Series:
    """Daily rates (quote per 1 base), indexed by Timestamp. Falls back to inverting the reverse pair."""
    def q(b: str, c: str) -> pd.Series:
        rows = s.execute(select(FxRate.date, FxRate.rate).where(FxRate.base == b, FxRate.quote == c)
                         .order_by(FxRate.date)).all()
        return pd.Series({pd.Timestamp(d): r for d, r in rows}, dtype=float)

    x = q(base, quote)
    if x.empty:
        rev = q(quote, base)
        x = (1 / rev[rev > 0]) if not rev.empty else x
    return x.dropna()


def summarize(x: pd.Series) -> dict:
    """Latest rate, % changes over PERIODS and year-to-date, and the 52-week range."""
    x = x.dropna()
    if x.empty:
        return {"rate": None, "as_of": None}
    last_day, last = x.index[-1], float(x.iloc[-1])
    out: dict = {"rate": last, "as_of": last_day.date()}

    def change_since(day: pd.Timestamp) -> float | None:
        ref = x[x.index <= day]
        if ref.empty or ref.index[-1] == last_day or not ref.iloc[-1]:
            return None
        return last / float(ref.iloc[-1]) - 1

    for label, days in PERIODS.items():
        out[label] = change_since(last_day - timedelta(days=days)) if label != "1D" else \
            (last / float(x.iloc[-2]) - 1 if len(x) > 1 and x.iloc[-2] else None)
    out["YTD"] = change_since(pd.Timestamp(last_day.year - 1, 12, 31))
    year = x[x.index > last_day - timedelta(days=365)]
    lo, hi = float(year.min()), float(year.max())
    out.update(low_52w=lo, high_52w=hi, pos_52w=(last - lo) / (hi - lo) if hi > lo else None)
    return out
