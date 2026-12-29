"""Alpha Vantage adapters: raw daily prices, overview ratios, news with sentiment.

Free keys are limited to a few calls per minute / day; keep it as a fallback.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd

from providers.base import (
    FundamentalRow,
    FundamentalsProvider,
    NewsItem,
    NewsProvider,
    PriceHistory,
    PriceProvider,
    Provider,
    ProviderError,
)
from providers.markets import base_symbol
from providers.registry import register

BASE = "https://www.alphavantage.co/query"

OVERVIEW_MAP = {
    "PERatio": "trailingPE", "ForwardPE": "forwardPE", "PriceToBookRatio": "priceToBook",
    "PriceToSalesRatioTTM": "priceToSalesTrailing12Months", "MarketCapitalization": "marketCap",
    "EVToEBITDA": "enterpriseToEbitda", "EPS": "trailingEps", "BookValue": "bookValue",
    "DividendPerShare": "dividendRate", "Beta": "beta", "ReturnOnEquityTTM": "returnOnEquity",
    "ReturnOnAssetsTTM": "returnOnAssets", "ProfitMargin": "profitMargins",
    "OperatingMarginTTM": "operatingMargins", "SharesOutstanding": "sharesOutstanding",
    "52WeekHigh": "fiftyTwoWeekHigh", "52WeekLow": "fiftyTwoWeekLow",
}


class _AlphaVantageBase(Provider):
    def query(self, **params) -> dict:
        params["apikey"] = self.require_secret("api_key")
        data = self.http_get(BASE, params=params).json()
        for k in ("Error Message", "Information", "Note"):
            if isinstance(data, dict) and k in data:
                raise ProviderError(f"alpha_vantage: {data[k][:200]}")
        return data

    def health_check(self) -> str:
        data = self.query(function="GLOBAL_QUOTE", symbol="IBM")
        price = (data.get("Global Quote") or {}).get("05. price")
        if not price:
            raise ProviderError("alpha_vantage: empty quote")
        return f"OK - IBM {price}"


@register("alpha_vantage")
class AlphaVantageProvider(_AlphaVantageBase, PriceProvider, FundamentalsProvider):

    def get_history(self, symbol: str, start: date, end: date) -> PriceHistory:
        sym = base_symbol(symbol)
        size = "compact" if (date.today() - start).days < 100 else "full"
        data = self.query(function="TIME_SERIES_DAILY", symbol=sym, outputsize=size)
        series = data.get("Time Series (Daily)") or {}
        rows = {
            pd.Timestamp(d): {"open": float(v["1. open"]), "high": float(v["2. high"]),
                              "low": float(v["3. low"]), "close": float(v["4. close"]),
                              "volume": float(v["5. volume"])}
            for d, v in series.items()
        }
        prices = pd.DataFrame.from_dict(rows, orient="index").sort_index()
        if not prices.empty:
            prices = prices[(prices.index >= pd.Timestamp(start)) & (prices.index <= pd.Timestamp(end))]
        divs = self._actions("DIVIDENDS", sym, "ex_dividend_date", "amount", start)
        splits = self._actions("SPLITS", sym, "effective_date", "split_factor", start)
        return PriceHistory(prices=prices, dividends=divs, splits=splits)

    def _actions(self, function: str, sym: str, date_key: str, val_key: str, start: date) -> pd.Series:
        try:
            data = self.query(function=function, symbol=sym).get("data") or []
        except ProviderError:
            return pd.Series(dtype=float)
        s = pd.Series({pd.Timestamp(d[date_key]): float(d[val_key]) for d in data
                       if d.get(date_key) and d.get(val_key) not in (None, "None")}, dtype=float)
        return s[s.index >= pd.Timestamp(start)].sort_index()

    def get_fundamentals(self, symbol: str) -> list[FundamentalRow]:
        data = self.query(function="OVERVIEW", symbol=base_symbol(symbol))
        today = date.today()
        rows = []
        for src, metric in OVERVIEW_MAP.items():
            try:
                rows.append(FundamentalRow(today, "snapshot", metric, float(data[src])))
            except (KeyError, TypeError, ValueError):
                continue
        return rows


@register("alpha_vantage_news")
class AlphaVantageNewsProvider(_AlphaVantageBase, NewsProvider):

    def get_news(self, symbol: str, since: datetime, keywords: list[str] | None = None) -> list[NewsItem]:
        since = max(since, datetime.now() - timedelta(days=365))
        data = self.query(function="NEWS_SENTIMENT", tickers=base_symbol(symbol),
                          time_from=since.strftime("%Y%m%dT%H%M"), limit=200, sort="LATEST")
        items = []
        for d in data.get("feed") or []:
            if not d.get("url") or not d.get("title"):
                continue
            ts = d.get("time_published")
            items.append(NewsItem(
                headline=d["title"], url=d["url"], source=d.get("source"),
                summary=d.get("summary") or None,
                published_at=datetime.strptime(ts, "%Y%m%dT%H%M%S") if ts else None,
            ))
        return items
