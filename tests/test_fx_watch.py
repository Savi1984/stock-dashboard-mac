"""Currencies page: adding/removing watched pairs, fetching their rates, and the summary numbers."""
from __future__ import annotations

from datetime import date

import pandas as pd
import pytest
from sqlalchemy import select

from analytics.fx import load_rates, summarize, watched_pairs
from db.models import FxRate, FxWatch
from db.session import session_scope
from tests.conftest import MockPrices


def test_add_pair_validates_and_stores(ingestor, db_path):
    assert ingestor.add_fx_pair(" sgd", "lkr ") == ("SGD", "LKR")
    with session_scope(db_path) as s:
        assert watched_pairs(s) == [("SGD", "LKR")]
    with pytest.raises(ValueError, match="already"):
        ingestor.add_fx_pair("SGD", "LKR")
    with pytest.raises(ValueError, match="different"):
        ingestor.add_fx_pair("USD", "usd")
    with pytest.raises(ValueError, match="3-letter"):
        ingestor.add_fx_pair("SG", "LKR")


def test_add_pair_rejects_pair_without_rates(ingestor):
    MockPrices.fail_symbols = {"XXXYYY=X", "USDYYY=X", "USDXXX=X"}
    with pytest.raises(ValueError, match="No exchange rates"):
        ingestor.add_fx_pair("XXX", "YYY")


def test_update_fx_fetches_watched_pairs_and_remove_keeps_rates(ingestor, db_path):
    ingestor.add_fx_pair("SGD", "LKR")
    assert ingestor.update_fx("SGD") == {}
    with session_scope(db_path) as s:
        assert s.scalar(select(FxRate.rate).where(FxRate.base == "SGD", FxRate.quote == "LKR").limit(1)) is not None
    ingestor.remove_fx_pair("SGD", "LKR")
    with session_scope(db_path) as s:
        assert s.scalar(select(FxWatch.base)) is None
        assert s.scalar(select(FxRate.rate).where(FxRate.base == "SGD").limit(1)) is not None


def test_load_rates_inverts_reverse_pair(db_path):
    with session_scope(db_path) as s:
        s.add(FxRate(base="USD", quote="SGD", date=date(2026, 1, 2), rate=1.25, provider="t"))
    with session_scope(db_path) as s:
        x = load_rates(s, "SGD", "USD")
    assert x.iloc[0] == pytest.approx(0.8)


def test_summarize_changes_and_range():
    idx = pd.bdate_range("2025-01-01", "2026-11-20")
    x = pd.Series(range(1, len(idx) + 1), index=idx, dtype=float)  # steadily rising
    k = summarize(x)
    assert k["rate"] == len(idx) and k["as_of"] == date(2026, 11, 20)
    assert k["1D"] == pytest.approx(len(idx) / (len(idx) - 1) - 1)
    assert all(k[p] > 0 for p in ("1W", "1M", "3M", "1Y", "YTD"))
    assert k["pos_52w"] == pytest.approx(1.0)
    assert summarize(pd.Series(dtype=float))["rate"] is None
