from datetime import date

import pandas as pd
import pytest
from sqlalchemy import select

from analytics.portfolio import (
    build_position,
    dividends_received,
    holdings,
    major_currency,
    quantity_series,
    value_history,
)
from db.models import FxRate, Transaction
from db.session import session_scope
from tests.conftest import TODAY


def trades(*rows):
    return pd.DataFrame([{"id": i, "trade_date": pd.Timestamp(d).date(), "side": side, "quantity": q,
                          "price": p, "fees": f} for i, (d, side, q, p, f) in enumerate(rows)])


NO_SPLITS = pd.Series(dtype=float)


def test_average_cost_and_realised_pl():
    tr = trades(("2024-01-02", "BUY", 10, 100, 5), ("2024-02-01", "BUY", 10, 120, 5),
                ("2024-03-01", "SELL", 5, 150, 5))
    p = build_position("X", tr, NO_SPLITS, date(2024, 4, 1))
    # cost 2210 for 20 shares -> 110.5 avg; selling 5 removes 552.5 of cost
    assert p.quantity == 15
    assert p.cost_basis == pytest.approx(2210 - 552.5)
    assert p.avg_cost == pytest.approx(110.5)
    assert p.realized == pytest.approx(5 * 150 - 5 - 552.5)
    assert p.fees == 15


def test_oversell_is_clamped_with_warning():
    p = build_position("X", trades(("2024-01-02", "BUY", 5, 10, 0), ("2024-01-03", "SELL", 8, 12, 0)),
                       NO_SPLITS, date(2024, 2, 1))
    assert p.quantity == 0 and p.warnings and p.realized == pytest.approx(10)


def test_split_after_purchase_multiplies_shares_not_cost():
    splits = pd.Series({pd.Timestamp("2024-06-10"): 4.0})
    tr = trades(("2024-01-02", "BUY", 10, 400, 0), ("2024-07-01", "SELL", 20, 120, 0))
    p = build_position("X", tr, splits, date(2024, 8, 1))
    assert p.quantity == 20  # 10 -> 40 after split, sold 20
    assert p.avg_cost == pytest.approx(100.0)
    assert p.realized == pytest.approx(20 * 120 - 2000)
    idx = pd.DatetimeIndex(pd.to_datetime(["2024-06-07", "2024-06-10", "2024-07-01"]))
    assert list(quantity_series(tr, splits, idx)) == [10, 40, 20]


def test_dividends_use_shares_held_before_ex_date():
    idx = pd.bdate_range("2024-01-01", "2024-12-31")
    tr = trades(("2024-03-01", "BUY", 100, 10, 0), ("2024-09-02", "SELL", 100, 11, 0))
    divs = pd.Series({pd.Timestamp("2024-02-15"): 0.5,   # before buying
                      pd.Timestamp("2024-05-15"): 0.5,   # held
                      pd.Timestamp("2024-03-01"): 0.2,   # ex-date = buy date -> not entitled
                      pd.Timestamp("2024-10-15"): 0.5})  # sold
    got = dividends_received(tr, NO_SPLITS, divs, idx)
    assert got.sum() == pytest.approx(50.0)


def test_minor_currency_units():
    assert major_currency("GBp") == ("GBP", 0.01)
    assert major_currency("usd") == ("USD", 1.0)


def test_holdings_and_fx_via_jobs(ingestor, db_path):
    ingestor.add_ticker("AAPL")  # mock: currency USD
    ingestor.update("AAPL")
    with session_scope(db_path) as s:
        s.add(Transaction(symbol="AAPL", trade_date=date(2026, 1, 5), side="BUY", quantity=10, price=90.0,
                          fees=0.0, currency="USD"))
    assert ingestor.update_fx("SGD") == {}
    with session_scope(db_path) as s:
        assert s.scalar(select(FxRate.rate).limit(1)) == 100.0  # mock close
        (h,) = holdings(s, "SGD", as_of=TODAY)
        assert h.quantity == 10 and h.price == 100.0
        assert h.unrealized == pytest.approx(100.0)
        assert h.home(h.market_value) == pytest.approx(1000 * 100.0)
        assert h.dividends == pytest.approx(10.0)  # one 1.0 dividend in June while holding 10
        hist = value_history(s, "SGD")
        assert hist["value"].iloc[-1] == pytest.approx(100_000.0)
        assert hist["invested"].iloc[-1] == pytest.approx(900 * 100.0)


def test_home_currency_needs_no_fx(ingestor, db_path):
    ingestor.add_ticker("AAPL")
    ingestor.update("AAPL")
    with session_scope(db_path) as s:
        s.add(Transaction(symbol="AAPL", trade_date=date(2026, 1, 5), side="BUY", quantity=1, price=50.0,
                          fees=0.0, currency="USD"))
    with session_scope(db_path) as s:
        (h,) = holdings(s, "USD", as_of=TODAY)
        assert h.fx == 1.0
