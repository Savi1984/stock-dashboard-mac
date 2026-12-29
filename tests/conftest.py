"""Mock providers and a temp database: ingestion is tested with no network (NFR-9)."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from db.session import migrate
from ingestion.service import Ingestor
from providers.base import (
    FilingItem,
    FilingsProvider,
    FundamentalRow,
    FundamentalsProvider,
    NewsItem,
    NewsProvider,
    PriceHistory,
    PriceProvider,
    Provider,
    ProviderError,
    SocialProvider,
    TickerInfo,
)
from providers.registry import Registry

TODAY = date(2026, 10, 16)  # a Friday


class MockPrices(Provider, PriceProvider):
    name = "mock_prices"
    calls: list[tuple] = []
    fail_symbols: set[str] = set()
    split_on: dict[str, tuple[date, float]] = {}

    def validate(self, symbol):
        if symbol.startswith("BAD"):
            return None
        return TickerInfo(symbol, name=f"{symbol} Corp", exchange="MOCK", currency="USD", sector="Tech")

    def get_history(self, symbol, start, end):
        MockPrices.calls.append((symbol, start, end))
        if symbol in self.fail_symbols:
            raise ProviderError("mock outage")
        idx = pd.bdate_range(start, end)
        close = pd.Series(100.0, index=idx)
        prices = pd.DataFrame({"open": close, "high": close + 1, "low": close - 1, "close": close,
                               "volume": 1000.0})
        divs = pd.Series({d: 1.0 for d in idx if d.month == 6 and d.day <= 7 and d.weekday() == 0},
                         dtype=float)
        splits = pd.Series(dtype=float)
        if symbol in self.split_on and start <= self.split_on[symbol][0] <= end:
            splits = pd.Series({pd.Timestamp(self.split_on[symbol][0]): self.split_on[symbol][1]})
        return PriceHistory(prices=prices, dividends=divs, splits=splits)


class BrokenPrices(Provider, PriceProvider):
    name = "broken_prices"

    def get_history(self, symbol, start, end):
        raise ProviderError("always down")


class MockFundamentals(Provider, FundamentalsProvider):
    name = "mock_fund"

    def get_fundamentals(self, symbol):
        return [FundamentalRow(TODAY, "snapshot", "trailingEps", 5.0),
                FundamentalRow(date(2025, 12, 31), "annual", "Diluted EPS", 5.0)]


class MockNews(Provider, NewsProvider):
    name = "mock_news"
    batch: list[NewsItem] = []

    def get_news(self, symbol, since, keywords=None):
        return [i for i in self.batch if i.published_at is None or i.published_at >= since]


class MockFilings(Provider, FilingsProvider):
    name = "mock_filings"

    def get_filings(self, symbol, since):
        return [FilingItem(title="10-K", url=f"https://x/{symbol}/10k", type="10-K",
                           filed_at=datetime(2026, 10, 1))]


class SgxOnlyFilings(Provider, FilingsProvider):
    name = "sgx_only"

    def get_filings(self, symbol, since):
        return [FilingItem(title="SGX ann", url=f"https://sgx/{symbol}", filed_at=datetime(2026, 10, 1))]


CLASSES = {c.name: c for c in (MockPrices, BrokenPrices, MockFundamentals, MockNews, MockFilings,
                               SgxOnlyFilings)}


def sources(**overrides):
    base = {
        "prices": [{"name": "broken_prices", "enabled": True, "retries": 0},
                   {"name": "mock_prices", "enabled": True, "retries": 0}],
        "fundamentals": [{"name": "mock_fund", "enabled": True, "retries": 0}],
        "news": [{"name": "mock_news", "enabled": True, "retries": 0}],
        "filings": [{"name": "mock_filings", "enabled": True, "markets": ["US"]},
                    {"name": "sgx_only", "enabled": True, "markets": ["SGX"]}],
        "social": [],
    }
    base.update(overrides)
    return base


@pytest.fixture(autouse=True)
def _reset_mocks():
    MockPrices.calls = []
    MockPrices.fail_symbols = set()
    MockPrices.split_on = {}
    MockNews.batch = []
    yield


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "test.db"
    migrate(path)
    return path


@pytest.fixture
def ingestor(db_path):
    settings = {"history_years": 1, "news_lookback_days": 30, "filings_lookback_days": 365,
                "retention_days": 90, "stale_after_days": 1}
    return Ingestor(registry=Registry(sources=sources(), classes=CLASSES), settings=settings,
                    db_path=db_path, today=lambda: TODAY)


def days_ago(n: int) -> datetime:
    return datetime.combine(TODAY, datetime.min.time()) - timedelta(days=n)
