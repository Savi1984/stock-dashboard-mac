"""Price indicators: moving averages, returns, 52-week position."""
from __future__ import annotations

import numpy as np
import pandas as pd


def sma(series: pd.Series, window: int) -> pd.Series:
    return series.rolling(window, min_periods=window).mean()


def pct_change_over(series: pd.Series, days: int) -> float | None:
    """Percent change from the last value on/before (last_date - days) to the last value."""
    s = series.dropna()
    if len(s) < 2:
        return None
    start = s[s.index <= s.index[-1] - pd.Timedelta(days=days)]
    if start.empty:
        return None
    return float(s.iloc[-1] / start.iloc[-1] - 1.0)


def day_change(series: pd.Series) -> float | None:
    s = series.dropna()
    if len(s) < 2 or not s.iloc[-2]:
        return None
    return float(s.iloc[-1] / s.iloc[-2] - 1.0)


def ytd_change(series: pd.Series) -> float | None:
    s = series.dropna()
    if s.empty:
        return None
    prior = s[s.index < pd.Timestamp(year=s.index[-1].year, month=1, day=1)]
    if prior.empty:
        return None
    return float(s.iloc[-1] / prior.iloc[-1] - 1.0)


def week52(series: pd.Series) -> tuple[float | None, float | None, float | None]:
    """(low, high, position 0..1) over the last 52 weeks."""
    s = series.dropna()
    if s.empty:
        return None, None, None
    window = s[s.index > s.index[-1] - pd.Timedelta(days=365)]
    lo, hi = float(window.min()), float(window.max())
    pos = (float(s.iloc[-1]) - lo) / (hi - lo) if hi > lo else None
    return lo, hi, pos


def rsi(series: pd.Series, window: int = 14) -> pd.Series:
    """Wilder's relative strength index (0-100)."""
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / window, min_periods=window, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / window, min_periods=window, adjust=False).mean()
    rs = gain / loss
    out = 100 - 100 / (1 + rs)
    return out.where(loss != 0, 100.0)


def atr(high: pd.Series, low: pd.Series, close: pd.Series, window: int = 14) -> pd.Series:
    """Average true range (Wilder smoothing), in price units."""
    prev = close.shift(1)
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / window, min_periods=window, adjust=False).mean()


def annualised_volatility(series: pd.Series, window: int = 20) -> float | None:
    r = np.log(series.dropna()).diff().dropna().tail(window)
    return float(r.std() * np.sqrt(252)) if len(r) >= window else None


def max_drawdown(series: pd.Series, days: int = 365) -> float | None:
    """Largest peak-to-trough fall over the last `days` (negative number)."""
    s = series.dropna()
    if s.empty:
        return None
    s = s[s.index > s.index[-1] - pd.Timedelta(days=days)]
    return float((s / s.cummax() - 1).min())
