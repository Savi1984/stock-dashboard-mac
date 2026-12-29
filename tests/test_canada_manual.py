"""Canadian market symbols and calendar; stocks entered by hand (delisted, e.g. DVAX). No network."""
from __future__ import annotations

from datetime import date

import pytest

from analytics.portfolio import holdings
from db.models import Ticker, Transaction
from db.session import session_scope
from ingestion.service import MANUAL_EXCHANGE
from ingestion.universe import MARKET_BENCHMARKS, benchmark_for
from providers.markets import MARKET_CURRENCY, market_for_symbol, market_holidays, normalize_symbol
from tests.conftest import TODAY


@pytest.mark.parametrize("typed,stored", [
    ("RY.TO", "RY.TO"), ("ry.to", "RY.TO"), ("TSX:RY", "RY.TO"), ("TSE:RY", "RY.TO"), ("RY TSX", "RY.TO"),
    ("BBD.B.TO", "BBD-B.TO"), ("TSX:BBD.B", "BBD-B.TO"), ("BIP.UN.TO", "BIP-UN.TO"),
    ("TSXV:ABC", "ABC.V"), ("CVE:ABC", "ABC.V"),
    # unchanged: US tickers and other markets
    ("AAPL", "AAPL"), ("BRK-B", "BRK-B"), ("DVAX", "DVAX"), ("JKH CSE", "JKH-N0000.CM"), ("700", "0700.HK"),
])
def test_canadian_symbols(typed, stored):
    assert normalize_symbol(typed) == stored


def test_canadian_market_setup():
    assert market_for_symbol("RY.TO") == "TSX" and market_for_symbol("ABC.V") == "TSXV"
    assert MARKET_CURRENCY["TSX"] == MARKET_CURRENCY["TSXV"] == "CAD"
    assert benchmark_for("RY.TO") == MARKET_BENCHMARKS["TSX"] == "XIU.TO"
    # Canada Day and Thanksgiving (2nd Monday of October) close the TSX; NYSE stays open on both
    tsx = market_holidays("TSX", date(2026, 1, 1), date(2026, 12, 31))
    assert date(2026, 7, 1) in tsx and date(2026, 10, 12) in tsx
    assert date(2026, 10, 12) not in market_holidays("US", date(2026, 10, 1), date(2026, 10, 31))


def test_manual_ticker_holds_value(ingestor, db_path):
    ingestor.add_manual_ticker("dvax", "Dynavax Technologies", "usd", price=15.5)
    with session_scope(db_path) as s:
        t = s.get(Ticker, "DVAX")
        assert (t.exchange, t.currency, t.on_watchlist, t.name) == (MANUAL_EXCHANGE, "USD", False,
                                                                     "Dynavax Technologies")
        s.add(Transaction(symbol="DVAX", trade_date=date(2026, 1, 5), side="BUY", quantity=100, price=10.0,
                          fees=0.0, currency="USD"))
    with session_scope(db_path) as s:
        h = holdings(s, "USD", as_of=TODAY)[0]
    assert h.price == 15.5 and h.market_value == pytest.approx(1550) and h.unrealized == pytest.approx(550)

    ingestor.set_manual_price("DVAX", 16.0, TODAY)
    with session_scope(db_path) as s:
        assert holdings(s, "USD", as_of=TODAY)[0].price == 16.0

    # a hand-entered stock can't be put on the watchlist (updates would only fail)
    with pytest.raises(ValueError):
        ingestor.add_ticker("DVAX")


def test_per_market_holdings_and_benchmark_shadow(db_path):
    from analytics.portfolio import benchmark_shadow
    from db.models import PriceDaily

    with session_scope(db_path) as s:
        s.add_all([Ticker(symbol="RY.TO", market="TSX", currency="CAD"), Ticker(symbol="AAPL", market="US", currency="USD"),
                   Ticker(symbol="XIU.TO", market="TSX", currency="CAD")])
        for d, ry, xiu in [(date(2026, 1, 5), 100.0, 30.0), (date(2026, 1, 6), 110.0, 60.0)]:
            s.add(PriceDaily(symbol="RY.TO", date=d, close=ry, provider="t"))
            s.add(PriceDaily(symbol="XIU.TO", date=d, close=xiu, provider="t"))
            s.add(PriceDaily(symbol="AAPL", date=d, close=200.0, provider="t"))
        s.add(Transaction(symbol="RY.TO", trade_date=date(2026, 1, 5), side="BUY", quantity=10, price=100.0,
                          fees=0.0, currency="CAD"))
        s.add(Transaction(symbol="AAPL", trade_date=date(2026, 1, 5), side="BUY", quantity=1, price=200.0,
                          fees=0.0, currency="USD"))
    with session_scope(db_path) as s:
        ca = holdings(s, "CAD", as_of=date(2026, 1, 6), symbols=["RY.TO"])
        shadow = benchmark_shadow(s, "CAD", "XIU.TO", symbols=["RY.TO"])
    assert [h.symbol for h in ca] == ["RY.TO"] and ca[0].home(ca[0].market_value) == pytest.approx(1100)
    # the same 1,000 CAD in the benchmark doubled with it
    assert shadow.iloc[-1] == pytest.approx(2000)


def test_appearance_setting_round_trip(tmp_path):
    import tomllib

    from config import get_appearance, set_appearance

    cfg = tmp_path / "config.toml"
    original = ('[server]\naddress = "localhost"\nport = 8502\n\n[browser]\ngatherUsageStats = false\n\n'
                '[client]\ntoolbarMode = "minimal"\n')
    cfg.write_text(original, encoding="utf-8")
    assert get_appearance(cfg) == "system"
    set_appearance("dark", cfg)
    assert get_appearance(cfg) == "dark"
    set_appearance("light", cfg)
    data = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert data["theme"] == {"base": "light"} and data["server"]["port"] == 8502
    set_appearance("system", cfg)
    assert get_appearance(cfg) == "system" and cfg.read_text(encoding="utf-8") == original
    # other theme keys survive switching to system
    cfg.write_text(original + '\n[theme]\nbase = "dark"\nprimaryColor = "#ff0000"\n', encoding="utf-8")
    set_appearance("system", cfg)
    assert tomllib.loads(cfg.read_text(encoding="utf-8"))["theme"] == {"primaryColor": "#ff0000"}
    assert get_appearance(tmp_path / "missing.toml") == "system"


def test_trade_with_missing_details_uses_placeholders(db_path):
    from analytics.portfolio import load_transactions
    from db.models import PriceDaily

    with session_scope(db_path) as s:
        s.add(Ticker(symbol="AAPL", market="US", currency="USD"))
        s.add(Transaction(symbol="AAPL", trade_date=date(2026, 1, 6), side="BUY", quantity=2, price=0.0,
                          fees=0.0, currency="USD", missing_details="date,price,fees"))
    with session_scope(db_path) as s:  # no history yet: price stays a 0 placeholder, flagged
        assert load_transactions(s)["price"].iloc[0] == 0.0
        assert "still missing date, fees, price" in holdings(s, "USD", as_of=date(2026, 1, 6))[0].warnings[-1]
        for d, px in [(date(2026, 1, 5), 150.0), (date(2026, 1, 6), 160.0)]:
            s.add(PriceDaily(symbol="AAPL", date=d, close=px, provider="t"))
    with session_scope(db_path) as s:  # history arrived: close on the trade date stands in
        tx = load_transactions(s)
        assert tx["price"].iloc[0] == 160.0 and tx["missing"].iloc[0] == "date,price,fees"
        assert holdings(s, "USD", as_of=date(2026, 1, 6))[0].cost_basis == pytest.approx(320)
        t = s.get(Transaction, int(tx["id"].iloc[0]))
        t.price, t.missing_details = 151.0, "date,fees"  # price filled in
    with session_scope(db_path) as s:
        assert load_transactions(s)["price"].iloc[0] == 151.0


def test_manual_ticker_needs_currency(ingestor):
    with pytest.raises(ValueError):
        ingestor.add_manual_ticker("XYZ", "X", "")
