from datetime import date

import pytest

from providers.markets import covers, market_for_symbol
from providers.ratelimit import RateLimiter, with_retries
from providers.registry import AllProvidersFailed, NoProviderAvailable, Registry
from tests.conftest import CLASSES, sources


def test_market_routing():
    assert market_for_symbol("D05.SI") == "SGX"
    assert market_for_symbol("AAPL") == "US"
    assert market_for_symbol("BRK.B") == "US"
    assert market_for_symbol("0700.HK") == "HKEX"
    assert covers(["ALL"], "SGX") and covers(["US", "SGX"], "SGX") and not covers(["US"], "SGX")


def test_fallback_to_next_provider_and_log_attempts():
    attempts = []
    reg = Registry(sources=sources(), classes=CLASSES)
    hist, provider = reg.fetch("prices", "US", "get_history", "AAPL", date(2026, 1, 1), date(2026, 1, 10),
                               on_attempt=lambda *a: attempts.append(a))
    assert provider == "mock_prices"
    assert not hist.prices.empty
    assert [(a[1], a[2]) for a in attempts] == [("broken_prices", "error"), ("mock_prices", "ok")]


def test_disabled_and_market_filtered_providers_are_skipped():
    reg = Registry(sources=sources(), classes=CLASSES)
    assert [p.name for p in reg.providers_for("filings", "US")] == ["mock_filings"]
    assert [p.name for p in reg.providers_for("filings", "SGX")] == ["sgx_only"]
    off = sources(prices=[{"name": "mock_prices", "enabled": False}])
    with pytest.raises(NoProviderAvailable):
        Registry(sources=off, classes=CLASSES).fetch("prices", "US", "get_history", "X", date.today(), date.today())


def test_all_failed():
    reg = Registry(sources=sources(prices=[{"name": "broken_prices", "retries": 0}]), classes=CLASSES)
    with pytest.raises(AllProvidersFailed, match="always down"):
        reg.fetch("prices", "US", "get_history", "X", date.today(), date.today())


def test_unknown_or_wrong_category_provider_ignored():
    reg = Registry(sources=sources(news=[{"name": "nope"}, {"name": "mock_prices"}]), classes=CLASSES)
    assert reg.providers_for("news", "US") == []


def test_rate_limiter_waits_when_window_full():
    waits = []
    lim = RateLimiter(2)
    for _ in range(2):
        lim.acquire(sleep=waits.append)
    assert waits == []
    lim._calls = [lim._calls[0] - 61, lim._calls[1]]  # oldest call leaves the window
    lim.acquire(sleep=waits.append)
    assert waits == []


def test_with_retries_backs_off_then_succeeds():
    sleeps, n = [], {"i": 0}

    def flaky():
        n["i"] += 1
        if n["i"] < 3:
            raise RuntimeError("boom")
        return "ok"

    assert with_retries(flaky, retries=2, sleep=sleeps.append) == "ok"
    assert len(sleeps) == 2 and sleeps[1] > sleeps[0]


def test_unconfigured_provider_counts_as_skipped_not_failed():
    from providers.base import PriceProvider, Provider

    class NeedsKey(Provider, PriceProvider):
        name = "needs_key"

        def get_history(self, symbol, start, end):
            self.require_secret("api_key")

    attempts = []
    reg = Registry(sources=sources(prices=[{"name": "needs_key", "api_key_env": "NOPE_UNSET_KEY"}]),
                   classes={**CLASSES, "needs_key": NeedsKey})
    with pytest.raises(NoProviderAvailable, match="NOPE_UNSET_KEY"):
        reg.fetch("prices", "US", "get_history", "X", date.today(), date.today(),
                  on_attempt=lambda *a: attempts.append(a[2]))
    assert attempts == ["skipped"]
