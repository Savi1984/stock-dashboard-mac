from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select

from analytics.industries import (
    build_snapshots,
    economy_phase,
    normalize_sector,
    peer_context,
    peer_context_all,
    sector_phase,
)
from analytics.portfolio import statement_pairs_needed
from analytics.signals import PROFILES, rules
from analytics.valuation import eps_fx, key_numbers
from db.models import Fundamental, FxRate, IndustrySnapshot, MacroSeries, PriceDaily, Ticker, ValuationSnapshot
from db.session import session_scope
from providers.markets import market_holidays, normalize_symbol


# ---------------------------------------------------------------- symbols, sectors, calendars
@pytest.mark.parametrize("typed,expected", [
    ("700", "0700.HK"), ("0700", "0700.HK"), ("0700 HK", "0700.HK"), ("700.hk", "0700.HK"),
    ("HKG:700", "0700.HK"), ("SEHK : 5", "0005.HK"), ("9988.HK", "9988.HK"),
    (" aapl ", "AAPL"), ("D05.SI", "D05.SI"), ("brk.b", "BRK.B"), ("ES3.SI", "ES3.SI"),
])
def test_normalize_symbol(typed, expected):
    assert normalize_symbol(typed) == expected


def test_normalize_sector_maps_yahoo_and_nasdaq_names_to_gics():
    assert normalize_sector("Technology") == "Information Technology"
    assert normalize_sector("Financial Services") == "Financials"
    assert normalize_sector("Finance") == "Financials"
    assert normalize_sector("Health Care") == "Health Care"
    assert normalize_sector("  ") is None


def test_hk_holidays_count_for_stale_flag():
    lunar_new_year = market_holidays("HKEX", date(2026, 2, 16), date(2026, 2, 20))
    assert date(2026, 2, 17) in lunar_new_year
    # Friday 13 Feb to Friday 20 Feb: 5 weekdays, minus the HK holidays in between
    days = np.busday_count(date(2026, 2, 13), date(2026, 2, 20), holidays=lunar_new_year)
    assert days < 5
    assert date(2026, 2, 17) not in market_holidays("US", date(2026, 2, 16), date(2026, 2, 20))


# ---------------------------------------------------------------- valuation figures
def _add_prices(s, sym, n=400, start=100.0, step=0.0, end=None):
    end = end or date.today()
    idx = pd.bdate_range(end=end, periods=n)
    for i, d in enumerate(idx):
        c = start + step * i
        s.add(PriceDaily(symbol=sym, date=d.date(), open=c, high=c, low=c, close=c, volume=1e6, provider="t"))


def _add_quarterly_eps(s, sym, eps_per_quarter, quarters=8):
    """Quarter ends spaced 91 days apart, oldest first, so four consecutive quarters span ~273 days."""
    last = date.today() - timedelta(days=60)
    values = eps_per_quarter if isinstance(eps_per_quarter, list) else [eps_per_quarter] * quarters
    for i, v in enumerate(values):
        pe = last - timedelta(days=91 * (len(values) - 1 - i))
        s.add(Fundamental(symbol=sym, period_end=pe, period_type="quarterly", metric="Diluted EPS", value=v,
                          provider="t"))


def _snapshot(s, sym, **metrics):
    for m, v in metrics.items():
        s.add(Fundamental(symbol=sym, period_end=date.today(), period_type="snapshot", metric=m, value=v,
                          provider="t"))


def test_statement_eps_converted_to_listing_currency(db_path):
    with session_scope(db_path) as s:
        s.add(Ticker(symbol="0700.HK", name="Tencent", market="HKEX", currency="HKD", financial_currency="CNY"))
        _add_prices(s, "0700.HK", start=110.0)
        _add_quarterly_eps(s, "0700.HK", 1.0)  # CNY per quarter -> 4.0 CNY a year
        _snapshot(s, "0700.HK", trailingEps=4.4)
    with session_scope(db_path) as s:
        assert eps_fx(s, "0700.HK").empty  # conversion needed, no rates yet
        k = key_numbers(s, "0700.HK")
        assert k.eps_ttm == pytest.approx(4.4)  # falls back to the provider's figure (already in HKD)
        for i in range(800):
            s.add(FxRate(base="CNY", quote="HKD", date=date.today() - timedelta(days=i), rate=1.1, provider="t"))
        assert statement_pairs_needed(s) == {("CNY", "HKD")}
    with session_scope(db_path) as s:
        k = key_numbers(s, "0700.HK")
        assert k.eps_ttm == pytest.approx(4.4)  # 4.0 CNY * 1.1
        assert k.pe == pytest.approx(110.0 / 4.4)


def test_pence_quotes_scale_pound_statements(db_path):
    with session_scope(db_path) as s:
        s.add(Ticker(symbol="ULVR.L", market="LSE", currency="GBp", financial_currency="GBP"))
    with session_scope(db_path) as s:
        assert eps_fx(s, "ULVR.L") == pytest.approx(100.0)


def test_peg_forward_pe_and_negative_earnings(db_path):
    with session_scope(db_path) as s:
        s.add_all([Ticker(symbol="GROW", market="US", currency="USD"), Ticker(symbol="LOSS", market="US", currency="USD")])
        _add_prices(s, "GROW", start=100.0)
        _add_quarterly_eps(s, "GROW", 1.25)  # 5.0 a year -> P/E 20
        _snapshot(s, "GROW", forwardEps=6.0, priceToBook=3.0)  # +20% growth -> PEG 1.0
        _add_prices(s, "LOSS", start=50.0)
        _add_quarterly_eps(s, "LOSS", -0.5)
    with session_scope(db_path) as s:
        k = key_numbers(s, "GROW")
        assert k.pe == pytest.approx(20.0)
        assert k.forward_pe == pytest.approx(100 / 6)
        assert k.eps_growth_fwd == pytest.approx(0.2)
        assert k.peg == pytest.approx(1.0)
        assert k.earnings_yield == pytest.approx(0.05)
        assert k.price_to_book == pytest.approx(3.0)
        loss = key_numbers(s, "LOSS")
        assert loss.pe is None and loss.pe_nm and loss.earnings_yield < 0


# ---------------------------------------------------------------- phases
def test_sector_phase_rules():
    early, _ = sector_phase({"excess_3m": 0.04, "excess_12m": -0.10, "eps_growth": 0.0, "eps_growth_prev": -0.1})
    mid, _ = sector_phase({"excess_3m": 0.03, "excess_12m": 0.08, "eps_growth": 0.15, "eps_growth_prev": 0.10})
    late, _ = sector_phase({"excess_3m": -0.03, "excess_12m": 0.12, "eps_growth": 0.10, "eps_growth_prev": 0.20})
    down, reasons = sector_phase({"excess_3m": -0.05, "excess_12m": -0.09, "eps_growth": -0.1,
                                  "eps_growth_prev": 0.02})
    assert (early, mid, late, down) == ("Early", "Mid", "Late", "Downturn")
    assert all(r["text"] for r in reasons)
    assert sector_phase({}) == (None, [])
    # prices say Downturn (1.5), earnings + economy say Mid (1 + 0.5): conflicting evidence
    tie, _ = sector_phase({"excess_3m": -0.14, "excess_12m": -0.16, "eps_growth": 0.4, "eps_growth_prev": 0.3},
                          {"phase": "Mid"})
    assert tie == "Mixed"


def _macro(s, sid, values, freq):
    idx = pd.date_range(end=pd.Timestamp.today().normalize(), periods=len(values), freq=freq)
    for d, v in zip(idx, values):
        s.add(MacroSeries(series_id=sid, date=d.date(), value=float(v), provider="t"))


def test_economy_downturn_when_unemployment_jumps(db_path):
    with session_scope(db_path) as s:
        _macro(s, "UNRATE", [3.6] * 24 + [3.9, 4.3, 4.6], "MS")  # 3-month average 1 point above its low
        _macro(s, "INDPRO", list(np.linspace(100, 104, 20)) + [103, 102, 100, 99], "MS")
        _macro(s, "T10Y2Y", [-0.3] * 200 + [0.2] * 40, "D")
    with session_scope(db_path) as s:
        e = economy_phase(s)
    assert e["phase"] == "Downturn"
    assert any("Sahm" in r["text"] for r in e["reasons"])


# ---------------------------------------------------------------- daily build and peer context
def test_build_snapshots_groups_and_peer_context(db_path):
    with session_scope(db_path) as s:
        s.add(Ticker(symbol="SPY", market="US", currency="USD", sector="Benchmark", on_watchlist=False))
        _add_prices(s, "SPY", start=100.0, step=0.0)
        # six semiconductor stocks with P/E 10..35 and different trends
        for i in range(6):
            sym = f"CHIP{i}"
            s.add(Ticker(symbol=sym, market="US", currency="USD", sector="Information Technology",
                         industry="Semiconductors", on_watchlist=False))
            _add_prices(s, sym, start=100.0, step=0.05 * i)
            _add_quarterly_eps(s, sym, [1.0] * 4 + [25.0 / (10 + 5 * i)] * 4)  # P/E rises with i
        s.add(Ticker(symbol="BANK", market="US", currency="USD", sector="Financials", industry="Banks",
                     on_watchlist=True))
        _add_prices(s, "BANK", start=50.0)
    with session_scope(db_path) as s:
        r = build_snapshots(s, date.today())
    assert r["stocks"] == 7  # benchmark excluded
    with session_scope(db_path) as s:
        semis = s.get(IndustrySnapshot, (date.today(), "US", "industry", "Semiconductors"))
        tech = s.get(IndustrySnapshot, (date.today(), "US", "sector", "Information Technology"))
        assert semis.members == 6 and semis.sector == "Information Technology"
        assert tech.excess_12m is not None and tech.excess_12m > 0  # rising stocks vs a flat benchmark
        assert tech.phase in ("Mid", "Late", "Early", "Downturn") and tech.reasons
        assert s.get(IndustrySnapshot, (date.today(), "US", "sector", "Financials")).phase is None  # too small
        assert s.scalar(select(ValuationSnapshot.pe).where(ValuationSnapshot.symbol == "CHIP0")) is not None
        ctx = peer_context(s, "CHIP0")
        assert ctx["level"] == "industry" and ctx["peers"] == 5
        assert ctx["pe_pct"] == 0.0  # the cheapest of the group
        assert ctx["ret6_pct"] == 0.0  # flat while its peers rose
        assert peer_context_all(s)["CHIP0"]["pe_pct"] == 0.0
        assert "phase" not in peer_context(s, "BANK")  # sector too small for a phase: no NaN leaking out


def test_signals_use_peer_context():
    ind = {"symbol": "X", "price": 10.0, "peers": {
        "group": "Banks", "level": "industry", "market": "US", "sector": "Financials", "peers": 9,
        "pe": 8.0, "pe_pct": 0.1, "median_pe": 12.0, "pe_peers": 9,
        "pb": 0.8, "pb_pct": 0.1, "median_pb": 1.2, "pb_peers": 9,
        "ret_6m": 0.2, "ret6_pct": 0.9, "ret6_peers": 9,
        "phase": "Early", "phase_reasons": [{"supports": "Early", "points": 1.5, "text": "Turning up: beat it."}]}}
    names = {s.name: s for s in rules(ind)}
    assert names["P/E vs industry peers"].score > 0
    assert names["Price/book vs industry peers"].score > 0
    assert names["Strength within industry"].score == 1
    assert names["Sector cycle"].score == 1 and "turning up" in names["Sector cycle"].detail
    assert all("industry" in p.weights for k, p in PROFILES.items() if k != "contrarian")  # contrarian buys laggards


def test_hsi_constituents_parsed(monkeypatch):
    from ingestion import universe

    rows = "".join(f"<tr><td>SEHK : {c}</td><td>Company {c}</td><td>Finance</td></tr>" for c in range(1, 61))
    html = f"<table id='constituents'><tr><th>Ticker</th><th>Name</th><th>Sub-index</th></tr>{rows}</table>"

    class R:
        text = html

        def raise_for_status(self):
            pass

    monkeypatch.setattr(universe.requests, "get", lambda *a, **k: R())
    out = universe.fetch_hsi()
    assert len(out) == 60 and out[0]["symbol"] == "0001.HK" and out[4]["symbol"] == "0005.HK"
