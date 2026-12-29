"""Provider interfaces and the records they return.

A provider class implements one or more category interfaces. Each interface
method receives plain arguments and returns plain records; providers never
touch the database (the ingestion layer does).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import requests

from config import env
from providers.ratelimit import RateLimiter, with_retries


class ProviderError(Exception):
    """A provider call failed; the registry falls back to the next provider."""


class NotCovered(ProviderError):
    """The provider cannot serve this symbol (e.g. unsupported listing)."""


class NotConfigured(ProviderError):
    """A required key/setting is missing from .env; treated as 'skipped', not a failure."""


@dataclass
class TickerInfo:
    symbol: str
    name: str | None = None
    exchange: str | None = None
    currency: str | None = None
    sector: str | None = None
    industry: str | None = None
    financial_currency: str | None = None  # currency of the financial statements


@dataclass
class PriceHistory:
    """Raw (unadjusted) daily OHLCV plus corporate actions.

    prices: DataFrame indexed by date with open, high, low, close, volume
    dividends: Series indexed by ex-date, raw amount per share at the time
    splits: Series indexed by date, ratio = new shares per old share
    """
    prices: pd.DataFrame
    dividends: pd.Series = field(default_factory=lambda: pd.Series(dtype=float))
    splits: pd.Series = field(default_factory=lambda: pd.Series(dtype=float))


@dataclass
class FundamentalRow:
    period_end: date
    period_type: str  # annual | quarterly | snapshot
    metric: str
    value: float | None


@dataclass
class NewsItem:
    headline: str
    url: str
    published_at: datetime | None = None
    source: str | None = None
    summary: str | None = None
    provider_item_id: str | None = None


@dataclass
class FilingItem:
    title: str
    url: str
    type: str | None = None
    filed_at: datetime | None = None
    provider_item_id: str | None = None


@dataclass
class SocialItem:
    url: str
    platform: str
    text_excerpt: str | None = None
    score: float | None = None
    sentiment: float | None = None
    posted_at: datetime | None = None
    provider_item_id: str | None = None


class Provider:
    """Common provider plumbing: config, keys, rate limiting, retries, HTTP."""

    name: str = "base"

    def __init__(self, cfg: dict[str, Any] | None = None):
        self.cfg = dict(cfg or {})
        self.timeout = float(self.cfg.get("timeout", 20))
        self.retries = int(self.cfg.get("retries", 2))
        self.limiter = RateLimiter.for_provider(self.name, self.cfg.get("rate_limit_per_min"))

    # -- config helpers -------------------------------------------------
    def secret(self, key: str) -> str | None:
        """Resolve a `<key>_env` setting to the value of that env variable (DS-2)."""
        return env(self.cfg.get(f"{key}_env"))

    def require_secret(self, key: str) -> str:
        val = self.secret(key)
        if not val:
            raise NotConfigured(f"{self.name}: {self.cfg.get(f'{key}_env', key)} is not set in .env")
        return val

    def missing_secrets(self) -> list[str]:
        return [v for k, v in self.cfg.items() if k.endswith("_env") and not env(v)]

    # -- calling ----------------------------------------------------------
    def call(self, fn, *args, **kwargs):
        """Run fn under this provider's rate limit with exponential back-off (NFR-3)."""
        def attempt():
            self.limiter.acquire()
            return fn(*args, **kwargs)
        return with_retries(attempt, retries=self.retries, no_retry=(NotCovered, NotConfigured))

    def http_get(self, url: str, params: dict | None = None, headers: dict | None = None):
        def do():
            r = requests.get(url, params=params, headers=headers, timeout=self.timeout)
            if r.status_code == 429:
                raise ProviderError(f"{self.name}: rate limited (HTTP 429)")
            if r.status_code >= 400:
                raise ProviderError(f"{self.name}: HTTP {r.status_code} for {r.url.split('?')[0]}")
            return r
        return self.call(do)

    def health_check(self) -> str:
        """Return a short success message or raise ProviderError."""
        raise NotImplementedError


class PriceProvider(ABC):
    @abstractmethod
    def get_history(self, symbol: str, start: date, end: date) -> PriceHistory: ...

    def validate(self, symbol: str) -> TickerInfo | None:
        """Return basic listing info if the symbol exists, else None (FR-1)."""
        hist = self.get_history(symbol, date.today() - timedelta(days=14), date.today())
        return TickerInfo(symbol=symbol) if not hist.prices.empty else None


class FundamentalsProvider(ABC):
    @abstractmethod
    def get_fundamentals(self, symbol: str) -> list[FundamentalRow]: ...

    def get_profile(self, symbol: str) -> TickerInfo | None:
        return None


class NewsProvider(ABC):
    @abstractmethod
    def get_news(self, symbol: str, since: datetime, keywords: list[str] | None = None) -> list[NewsItem]: ...


class FilingsProvider(ABC):
    @abstractmethod
    def get_filings(self, symbol: str, since: datetime) -> list[FilingItem]: ...


class SocialProvider(ABC):
    @abstractmethod
    def get_posts(self, symbol: str, keywords: list[str], since: datetime) -> list[SocialItem]: ...


CATEGORY_INTERFACES = {
    "prices": PriceProvider,
    "fundamentals": FundamentalsProvider,
    "news": NewsProvider,
    "filings": FilingsProvider,
    "social": SocialProvider,
}
