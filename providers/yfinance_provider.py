"""yfinance adapters: prices, fundamentals and news (unofficial, rate-limited)."""
from __future__ import annotations

import math
import threading
import time
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from config import ca_bundle
from providers.base import (
    FundamentalRow,
    FundamentalsProvider,
    NewsItem,
    NewsProvider,
    NotCovered,
    PriceHistory,
    PriceProvider,
    Provider,
    ProviderError,
    TickerInfo,
)
from providers.markets import market_for_symbol
from providers.registry import register

SNAPSHOT_METRICS = [
    "trailingPE", "forwardPE", "priceToBook", "priceToSalesTrailing12Months", "marketCap",
    "enterpriseValue", "enterpriseToEbitda", "trailingEps", "forwardEps", "bookValue",
    "dividendRate", "trailingAnnualDividendRate", "payoutRatio", "beta", "returnOnEquity",
    "returnOnAssets", "profitMargins", "operatingMargins", "grossMargins", "debtToEquity",
    "currentRatio", "revenueGrowth", "earningsGrowth", "sharesOutstanding",
    "fiftyTwoWeekHigh", "fiftyTwoWeekLow", "totalCash", "totalDebt", "freeCashflow",
    "shortPercentOfFloat", "heldPercentInstitutions", "numberOfAnalystOpinions",
]
# Snapshot figures Yahoo derives from its own last price. For CSE listings that price stopped
# updating in Feb 2026, so these are left out there (providers/cse.py supplies live ones).
PRICE_BASED_METRICS = {"trailingPE", "forwardPE", "priceToBook", "priceToSalesTrailing12Months", "marketCap",
                       "enterpriseValue", "enterpriseToEbitda", "fiftyTwoWeekHigh", "fiftyTwoWeekLow"}


_local = threading.local()


def _yf():
    import yfinance as yf  # imported lazily: slow import
    return yf


def _session():
    """Per-thread session that trusts the configured CA bundle (None = yfinance default)."""
    bundle = ca_bundle()
    if not bundle:
        return None
    if getattr(_local, "session", None) is None:
        from curl_cffi import requests as curl_requests
        _local.session = curl_requests.Session(impersonate="chrome", verify=bundle)
    return _local.session


def _ticker(symbol: str):
    return _yf().Ticker(symbol, session=_session())


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


_INFO_TTL = 600.0  # seconds; get_profile right after get_fundamentals reuses the same .info
_info_cache: dict[str, tuple[float, dict]] = {}
_info_lock = threading.Lock()


def _cached_info(symbol: str) -> dict | None:
    with _info_lock:
        hit = _info_cache.get(symbol)
    return hit[1] if hit and time.monotonic() - hit[0] < _INFO_TTL else None


def _info(symbol: str) -> dict:
    try:
        info = _ticker(symbol).info or {}
    except Exception:  # noqa: BLE001 - .info is flaky; callers treat it as optional
        return {}
    if info:
        with _info_lock:
            _info_cache[symbol] = (time.monotonic(), info)
            if len(_info_cache) > 2000:
                _info_cache.clear()
    return info


def _profile(symbol: str, info: dict) -> TickerInfo:
    return TickerInfo(
        symbol=symbol,
        name=info.get("longName") or info.get("shortName"),
        exchange=info.get("fullExchangeName") or info.get("exchange"),
        currency=info.get("currency"),
        sector=info.get("sector"),
        industry=info.get("industry"),
        financial_currency=info.get("financialCurrency"),
    )


@register("yfinance")
class YFinanceProvider(Provider, PriceProvider, FundamentalsProvider):

    def get_history(self, symbol: str, start: date, end: date) -> PriceHistory:
        return self.call(self._history, symbol, start, end)

    def _history(self, symbol: str, start: date, end: date) -> PriceHistory:
        t = _ticker(symbol)
        df = t.history(start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                       interval="1d", auto_adjust=False, actions=True, timeout=self.timeout)
        return _to_history(_drop_stale_tail(df, symbol))

    def get_history_many(self, symbols: list[str], start: date, end: date) -> dict[str, PriceHistory]:
        """One batched download for many symbols (used for the screening universe)."""
        def fetch():
            return _yf().download(symbols, start=start.isoformat(), end=(end + timedelta(days=1)).isoformat(),
                                  interval="1d", auto_adjust=False, actions=True, group_by="ticker",
                                  threads=True, progress=False, timeout=self.timeout, session=_session())
        df = self.call(fetch)
        out: dict[str, PriceHistory] = {}
        if df is None or df.empty:
            return out
        for sym in symbols:
            if isinstance(df.columns, pd.MultiIndex):
                if sym not in df.columns.get_level_values(0):
                    continue
                sub = df[sym]
            else:
                sub = df
            sub = _drop_stale_tail(sub.dropna(how="all"), sym)
            if not sub.empty:
                out[sym] = _to_history(sub)
        return out

    def validate(self, symbol: str) -> TickerInfo | None:
        hist = self.get_history(symbol, date.today() - timedelta(days=14), date.today())
        if hist.prices.empty:
            return None
        info = self.call(_info, symbol)
        return _profile(symbol, info)

    def get_profile(self, symbol: str) -> TickerInfo | None:
        info = _cached_info(symbol) or self.call(_info, symbol)
        return _profile(symbol, info) if info else None

    def get_fundamentals(self, symbol: str) -> list[FundamentalRow]:
        return self.call(self._fundamentals, symbol)

    def _fundamentals(self, symbol: str) -> list[FundamentalRow]:
        t = _ticker(symbol)
        rows: list[FundamentalRow] = []
        seen: set[tuple] = set()

        info = _info(symbol)
        today = date.today()
        stale_price = market_for_symbol(symbol) == "CSE"
        for m in SNAPSHOT_METRICS:
            if stale_price and m in PRICE_BASED_METRICS:
                continue
            v = _num(info.get(m))
            if v is not None:
                rows.append(FundamentalRow(today, "snapshot", m, v))
                seen.add((today, "snapshot", m))

        statements = [
            ("annual", "income_stmt"), ("quarterly", "quarterly_income_stmt"),
            ("annual", "balance_sheet"), ("quarterly", "quarterly_balance_sheet"),
            ("annual", "cashflow"), ("quarterly", "quarterly_cashflow"),
        ]
        for period_type, attr in statements:
            try:
                df = getattr(t, attr)
            except Exception:  # noqa: BLE001 - some listings lack a statement
                continue
            if df is None or df.empty:
                continue
            for col in df.columns:
                pe = pd.Timestamp(col).date()
                for metric, v in df[col].items():
                    key = (pe, period_type, str(metric))
                    val = _num(v)
                    if val is None or key in seen:
                        continue
                    seen.add(key)
                    rows.append(FundamentalRow(pe, period_type, str(metric), val))
        if not rows:
            raise NotCovered(f"yfinance has no fundamentals for {symbol}")
        return rows

    def health_check(self) -> str:
        hist = self.get_history("AAPL", date.today() - timedelta(days=10), date.today())
        if hist.prices.empty:
            raise ProviderError("yfinance returned no data for AAPL")
        return f"OK - {len(hist.prices)} recent AAPL bars"


@register("yfinance_news")
class YFinanceNewsProvider(Provider, NewsProvider):

    def get_news(self, symbol: str, since: datetime, keywords: list[str] | None = None) -> list[NewsItem]:
        raw = self.call(self._raw_news, symbol, keywords or [])
        items = [i for i in (_parse_news(r) for r in raw or []) if i]
        return [i for i in items if i.published_at is None or i.published_at >= since]

    def _raw_news(self, symbol: str, keywords: list[str]) -> list[dict]:
        try:
            raw = _ticker(symbol).get_news(count=50)
        except Exception:  # noqa: BLE001 - endpoint is unstable; fall back to search
            raw = []
        if raw:
            return raw
        # Yahoo's ticker news endpoint has been returning 404; its search API still has
        # news. Search the symbol, then company name/keywords, keeping only items Yahoo
        # tags with this ticker (name searches are noisy).
        sym = symbol.upper()
        out: dict[str, dict] = {}
        queries = [sym] + [k for k in keywords if k and not k.lower().startswith("r/")][:3]
        for n, q in enumerate(queries):
            found = _yf().Search(q, max_results=1, news_count=50, include_cb=False,
                                 session=_session(), timeout=self.timeout).news or []
            for r in found:
                related = r.get("relatedTickers") or []
                if sym in related or (n == 0 and not related):
                    out.setdefault(r.get("uuid") or r.get("link"), r)
        return list(out.values())

    def health_check(self) -> str:
        n = len(self.get_news("AAPL", datetime(2000, 1, 1)))
        return f"OK - {n} AAPL headlines"


def _parse_news(r: dict) -> NewsItem | None:
    c = r.get("content") if isinstance(r.get("content"), dict) else None
    if c:  # yfinance >= 0.2.50 format
        url = ((c.get("canonicalUrl") or {}).get("url")
               or (c.get("clickThroughUrl") or {}).get("url"))
        pub = c.get("pubDate") or c.get("displayTime")
        published = (pd.Timestamp(pub).tz_convert("UTC").tz_localize(None).to_pydatetime()
                     if pub else None)
        title = c.get("title")
        source = (c.get("provider") or {}).get("displayName")
        summary = c.get("summary") or c.get("description")
        item_id = r.get("id") or c.get("id")
    else:  # legacy format
        url, title = r.get("link"), r.get("title")
        ts = r.get("providerPublishTime")
        published = (datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None) if ts else None)
        source, summary, item_id = r.get("publisher"), None, r.get("uuid")
    if not url or not title:
        return None
    return NewsItem(headline=title, url=url, published_at=published, source=source,
                    summary=summary or None, provider_item_id=item_id)


def _drop_stale_tail(df: pd.DataFrame | None, symbol: str) -> pd.DataFrame | None:
    """Yahoo stopped updating CSE listings (last trades 18 Feb 2026) but keeps repeating the last
    close with zero volume. Cut a CSE history at its last day with traded volume."""
    if df is None or df.empty or "Volume" not in df.columns or market_for_symbol(symbol) != "CSE":
        return df
    traded = df.index[df["Volume"].fillna(0) > 0]
    return df.loc[:traded.max()] if len(traded) else df.iloc[0:0]


def _to_history(df: pd.DataFrame | None) -> PriceHistory:
    """Yahoo daily frame -> raw (unadjusted) prices, dividends and splits."""
    if df is None or df.empty:
        return PriceHistory(prices=pd.DataFrame(columns=["open", "high", "low", "close", "volume"]))
    df = df.copy()
    df.index = pd.to_datetime([d.date() for d in df.index])
    df = df[~df.index.duplicated(keep="last")].sort_index()

    splits = df.get("Stock Splits", pd.Series(0.0, index=df.index))
    splits = splits[splits.fillna(0) > 0].astype(float)
    divs = df.get("Dividends", pd.Series(0.0, index=df.index))
    divs = divs[divs.fillna(0) > 0].astype(float)

    # Yahoo's OHLC (even with auto_adjust=False) and dividends are split-adjusted.
    # Undo that so we store raw prices as they traded (FR-9).
    factor = _split_factor_after(df.index, splits)
    prices = pd.DataFrame({
        "open": df["Open"] * factor,
        "high": df["High"] * factor,
        "low": df["Low"] * factor,
        "close": df["Close"] * factor,
        "volume": df["Volume"] / factor,
    }, index=df.index).dropna(subset=["close"])
    raw_divs = divs * _split_factor_after(divs.index, splits) if not divs.empty else divs
    return PriceHistory(prices=prices, dividends=raw_divs, splits=splits)


def _split_factor_after(index: pd.Index, splits: pd.Series) -> pd.Series:
    """For each date: product of split ratios that happen strictly after it."""
    factor = pd.Series(1.0, index=index)
    for d, ratio in splits.items():
        if ratio and ratio > 0:
            factor[index < d] *= float(ratio)
    return factor
