"""Adjusted prices computed locally from raw prices, dividends and splits (FR-9).

Raw prices stay exactly as they traded; adjustment factors are recomputed on
read, so history stays consistent whenever a new split or dividend arrives.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _factor_after(index: pd.DatetimeIndex, events: pd.Series, values: np.ndarray) -> pd.Series:
    """For each date: product of `values` for events dated strictly after it."""
    # An event affects the `pos` dates before it (pos = number of dates < event date).
    # Put its value on the last affected date, then take a reverse cumulative product.
    mult = np.ones(len(index))
    pos = pd.DatetimeIndex(index).searchsorted(pd.DatetimeIndex(events.index), side="left")
    for p, v in zip(pos, values):
        if p > 0:
            mult[p - 1] *= v
    return pd.Series(np.cumprod(mult[::-1])[::-1], index=index)


def split_factor(index: pd.DatetimeIndex, splits: pd.Series) -> pd.Series:
    """Product of split ratios occurring strictly after each date."""
    if splits is None or splits.empty:
        return pd.Series(1.0, index=index)
    s = splits[(splits > 0)].astype(float).sort_index()
    return _factor_after(index, s, s.to_numpy())


def dividend_factor(close: pd.Series, dividends: pd.Series) -> pd.Series:
    """CRSP-style total-return factor: for each ex-date, multiply all earlier
    prices by (1 - dividend / previous raw close)."""
    if dividends is None or dividends.empty or close.empty:
        return pd.Series(1.0, index=close.index)
    d = dividends[dividends > 0].astype(float).sort_index()
    pos = np.asarray(close.index.searchsorted(pd.DatetimeIndex(d.index), side="left"))
    prev_close = np.where(pos > 0, close.to_numpy()[np.maximum(pos - 1, 0)], np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        f = 1.0 - d.to_numpy() / prev_close
    f = np.where((f > 0) & (f < 1), f, 1.0)
    return _factor_after(close.index, d, f)


def adjust(prices: pd.DataFrame, dividends: pd.Series | None = None,
           splits: pd.Series | None = None) -> pd.DataFrame:
    """Return prices with extra columns:

    split_close  - close adjusted for splits only (comparable per-share price)
    adj_close    - close adjusted for splits and dividends (total return)
    adj_open/high/low - same total-return adjustment applied to OHLC
    """
    out = prices.copy()
    if out.empty:
        for c in ("split_close", "adj_close", "adj_open", "adj_high", "adj_low"):
            out[c] = pd.Series(dtype=float)
        return out
    out.index = pd.DatetimeIndex(out.index)
    sf = split_factor(out.index, splits if splits is not None else pd.Series(dtype=float))
    df = dividend_factor(out["close"], dividends if dividends is not None else pd.Series(dtype=float))
    out["split_close"] = out["close"] / sf
    total = df / sf
    out["adj_close"] = out["close"] * total
    for c in ("open", "high", "low"):
        if c in out:
            out[f"adj_{c}"] = out[c] * total
    return out


def split_adjusted_dividends(dividends: pd.Series, splits: pd.Series | None) -> pd.Series:
    """Dividends expressed in today's share count (comparable over time)."""
    if dividends is None or dividends.empty:
        return pd.Series(dtype=float)
    idx = pd.DatetimeIndex(dividends.index)
    sf = split_factor(idx, splits if splits is not None else pd.Series(dtype=float))
    return pd.Series(dividends.values / sf.values, index=idx)
