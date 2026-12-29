"""Valuation metrics and trends, computed from stored data."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, timedelta

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from analytics.adjust import adjust, split_adjusted_dividends
from analytics.data import load_dividends, load_fundamentals, load_prices, load_splits, latest_snapshot
from analytics.indicators import day_change, pct_change_over, week52, ytd_change

EPS_METRICS = ("Diluted EPS", "Basic EPS")
ANNUAL_LAG, QUARTER_LAG = 60, 45  # days from period end until results are typically published


@dataclass
class KeyNumbers:
    symbol: str
    price: float | None = None
    price_date: str | None = None
    change_1d: float | None = None
    change_1m: float | None = None
    change_ytd: float | None = None
    change_1y: float | None = None
    pe: float | None = None
    pe_nm: bool = False  # P/E not meaningful: trailing earnings are zero or negative
    eps_ttm: float | None = None  # in the listing's quoted currency
    forward_pe: float | None = None
    eps_growth_fwd: float | None = None  # analysts' next-year EPS vs trailing
    peg: float | None = None  # P/E / expected EPS growth in percent (FR-36)
    earnings_yield: float | None = None
    price_to_book: float | None = None
    dividend_yield: float | None = None
    week52_low: float | None = None
    week52_high: float | None = None
    week52_pos: float | None = None
    market_cap: float | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def ttm_dividends(split_close: pd.Series, divs_split_adj: pd.Series) -> pd.Series:
    """Trailing-12-month dividends per share (split-adjusted) at each price date."""
    if divs_split_adj.empty:
        return pd.Series(0.0, index=split_close.index)
    daily = divs_split_adj.groupby(level=0).sum().reindex(
        split_close.index.union(divs_split_adj.index), fill_value=0.0)
    return daily.rolling("365D").sum().reindex(split_close.index).fillna(0.0)


def dividend_yield_series(prices_adj: pd.DataFrame, dividends: pd.Series, splits: pd.Series) -> pd.Series:
    if prices_adj.empty:
        return pd.Series(dtype=float)
    d = split_adjusted_dividends(dividends, splits)
    return ttm_dividends(prices_adj["split_close"], d) / prices_adj["split_close"]


def _metric(fund: pd.DataFrame, period_type: str) -> pd.Series:
    sub = fund[fund["period_type"] == period_type]
    for metric in EPS_METRICS:
        x = sub[sub["metric"] == metric].set_index("period_end")["value"].sort_index()
        if not x.empty:
            return x[~x.index.duplicated(keep="last")]
    return pd.Series(dtype=float)


def eps_fx(s: Session, symbol: str) -> pd.Series | float | None:
    """Factor that converts statement EPS into the listing's quoted currency.

    None when no conversion is needed (or the statement currency is unknown); a float for a
    fixed factor (GBP statements, GBp quotes); otherwise daily FX rates (statement -> listing),
    empty when they have not been fetched yet.
    """
    from analytics.portfolio import major_currency
    from db.models import FxRate, Ticker

    t = s.get(Ticker, symbol)
    if t is None or not t.financial_currency or not t.currency:
        return None
    fin, fin_mult = major_currency(t.financial_currency)
    quote, quote_mult = major_currency(t.currency)
    scale = fin_mult / quote_mult
    if fin == quote:
        return None if scale == 1 else scale
    rows = s.execute(select(FxRate.date, FxRate.rate).where(FxRate.base == fin, FxRate.quote == quote)
                     .order_by(FxRate.date)).all()
    if not rows:
        return pd.Series(dtype=float)
    return pd.Series([r[1] * scale for r in rows], index=pd.to_datetime([r[0] for r in rows]), dtype=float)


def _convert(eps: pd.Series, fx: pd.Series | float | None) -> pd.Series:
    if fx is None or eps.empty:
        return eps
    if isinstance(fx, (int, float)):
        return eps * float(fx)
    if fx.empty:
        return pd.Series(dtype=float)  # conversion needed but no rates yet: no EPS rather than a wrong one
    rate = fx.reindex(fx.index.union(eps.index)).ffill().bfill().reindex(eps.index)
    return eps * rate


def eps_series(fund: pd.DataFrame, fx: pd.Series | float | None = None) -> pd.Series:
    """Trailing EPS indexed by the date it became public.

    Uses the sum of four consecutive quarters where available (most current),
    otherwise the fiscal-year figure. Dates are shifted by a typical reporting
    lag so historical P/E only uses earnings that were already published.
    `fx` (from eps_fx) converts statements reported in another currency, at the
    rate on each publication date.
    """
    if fund.empty:
        return pd.Series(dtype=float)
    annual = _metric(fund, "annual")
    out = {pd.Timestamp(d) + pd.Timedelta(days=ANNUAL_LAG): v for d, v in annual.items()}
    q = _metric(fund, "quarterly")
    for i in range(3, len(q)):
        window = q.iloc[i - 3:i + 1]
        span = (window.index[-1] - window.index[0]).days
        if 240 <= span <= 300:  # four consecutive quarters (~273 days first-to-last)
            out[pd.Timestamp(q.index[i]) + pd.Timedelta(days=QUARTER_LAG)] = float(window.sum())
    return _convert(pd.Series(out, dtype=float).sort_index(), fx)


def pe_series(prices_adj: pd.DataFrame, fund: pd.DataFrame, fx: pd.Series | float | None = None) -> pd.Series:
    """P/E over time: split-adjusted close / latest published trailing EPS at each date.

    EPS is reported in post-split share terms by the provider, so it is compared
    to the split-adjusted close. Negative EPS gives no P/E.
    """
    eps = eps_series(fund, fx)
    if prices_adj.empty or eps.empty:
        return pd.Series(dtype=float)
    left = pd.DataFrame({"date": pd.DatetimeIndex(prices_adj.index).astype("datetime64[ns]"),
                         "split_close": prices_adj["split_close"].to_numpy()})
    right = pd.DataFrame({"date": pd.DatetimeIndex(eps.index).astype("datetime64[ns]"),
                          "eps": eps.to_numpy()})
    merged = pd.merge_asof(left.sort_values("date"), right.sort_values("date"), on="date")
    merged = merged.set_index("date")
    pe = merged["split_close"] / merged["eps"]
    return pe.where(merged["eps"] > 0)


def key_numbers(s: Session, symbol: str) -> KeyNumbers:
    """Headline numbers. Only the last ~13 months are needed: every figure here is
    a ratio within that window, and adjustment factors outside it cancel out."""
    since = date.today() - timedelta(days=400)
    prices = load_prices(s, symbol, since)
    k = KeyNumbers(symbol=symbol)
    if prices.empty:
        return k
    divs, splits = load_dividends(s, symbol, since), load_splits(s, symbol, since)
    adj = adjust(prices, divs, splits)
    snap = latest_snapshot(s, symbol)

    k.price = float(adj["close"].iloc[-1])
    k.price_date = adj.index[-1].date().isoformat()
    k.change_1d = day_change(adj["adj_close"])
    k.change_1m = pct_change_over(adj["adj_close"], 30)
    k.change_ytd = ytd_change(adj["adj_close"])
    k.change_1y = pct_change_over(adj["adj_close"], 365)
    k.week52_low, k.week52_high, k.week52_pos = week52(adj["split_close"])

    dy = dividend_yield_series(adj, divs, splits)
    k.dividend_yield = float(dy.iloc[-1]) if not dy.empty else None

    # Prefer EPS from the stored statements (consistent with the P/E history);
    # the provider's trailingEps/trailingPE are only a fallback - they can be stale or mismatched.
    # The provider's figures are already in the listing currency.
    eps = eps_series(load_fundamentals(s, symbol), eps_fx(s, symbol))
    if not eps.empty:
        k.eps_ttm = float(eps.iloc[-1])
    elif snap.get("trailingEps") is not None:
        k.eps_ttm = float(snap["trailingEps"])
    if k.eps_ttm is not None:
        k.pe_nm = k.eps_ttm <= 0
        k.pe = k.price / k.eps_ttm if k.eps_ttm > 0 else None
        k.earnings_yield = k.eps_ttm / k.price if k.price else None
    elif snap.get("trailingPE"):
        k.pe = snap["trailingPE"]
        k.earnings_yield = 1 / k.pe if k.pe else None
    fwd_eps = snap.get("forwardEps")
    if fwd_eps and fwd_eps > 0:
        k.forward_pe = k.price / fwd_eps
        if k.eps_ttm and k.eps_ttm > 0:
            k.eps_growth_fwd = fwd_eps / k.eps_ttm - 1
            if k.pe and k.eps_growth_fwd > 0:
                k.peg = k.pe / (k.eps_growth_fwd * 100)
    elif snap.get("forwardPE") and snap["forwardPE"] > 0:
        k.forward_pe = snap["forwardPE"]
    k.price_to_book = snap.get("priceToBook")
    k.market_cap = snap.get("marketCap")
    return k
