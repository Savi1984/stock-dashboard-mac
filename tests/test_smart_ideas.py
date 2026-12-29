from datetime import date, timedelta

import pandas as pd
import pytest
from sqlalchemy import select

from analytics.ideas import performance, run_ideas
from analytics.signals import PROFILES, assess
from db.models import (
    FundFiling,
    FundHolding,
    IdeaSnapshot,
    InsiderTrade,
    PriceDaily,
    SignalSnapshot,
    Split,
    Ticker,
    UniverseMember,
)
from db.session import session_scope
from ingestion import smart_money as sm
from ingestion.daily import run_phases
from ingestion.universe import memberships, universe_symbols
from providers.base import PriceHistory

FORM4 = b"""<?xml version="1.0"?>
<ownershipDocument>
  <issuer><issuerCik>0000320193</issuerCik><issuerName>Apple Inc.</issuerName>
    <issuerTradingSymbol>AAPL</issuerTradingSymbol></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>0001</rptOwnerCik><rptOwnerName>Doe Jane</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isDirector>1</isDirector><isOfficer>1</isOfficer>
      <officerTitle>CFO</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionDate><value>2026-10-01</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value>1000</value></transactionShares>
        <transactionPricePerShare><value>150.5</value></transactionPricePerShare>
        <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode></transactionAmounts>
      <postTransactionAmounts><sharesOwnedFollowingTransaction><value>5000</value></sharesOwnedFollowingTransaction>
      </postTransactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>"""

PTR_TEXT = """Name: Hon. Jane Member ID Owner Asset Transaction Type Date Notification Date Amount Cap.
Gains > $200? SP Apple Inc. - Common Stock (AAPL) [ST] P 09/22/2026 09/25/2026 $1,001 - $15,000
F S : New JT Microsoft Corporation (MSFT) [ST] S (partial) 09/23/2026 09/25/2026 $15,001 -
$50,000 Treasury Bill (3-Month) [GS] P 09/24/2026 09/25/2026 $100,001 - $250,000"""


def test_parse_form4():
    (row,) = sm.parse_form4(FORM4)
    assert row["symbol"] == "AAPL" and row["code"] == "P" and row["shares"] == 1000
    assert row["value"] == pytest.approx(150500) and row["relationship"] == "Director, CFO"
    assert row["trade_date"] == date(2026, 10, 1) and row["acquired"] is True


def test_parse_ptr_text():
    rows = sm.parse_ptr_text(PTR_TEXT)
    assert [(r["symbol"], r["tx_type"], r["owner"]) for r in rows] == [
        ("AAPL", "Purchase", "SP"), ("MSFT", "Sale (partial)", "JT"), (None, "Purchase", None)]
    assert rows[1]["amount_min"] == 15001 and rows[1]["amount_max"] == 50000
    assert rows[0]["asset"].startswith("Apple Inc.")


def add_fund(s, cik, name, period, holdings):
    acc = f"{cik}-{period}"
    s.add(FundFiling(accession=acc, cik=cik, fund=name, period=period, filed_at=period + timedelta(days=40)))
    for sym, shares in holdings.items():
        s.add(FundHolding(accession=acc, cik=cik, period=period, cusip=sym.ljust(9, "0"), symbol=sym,
                          issuer=sym, shares=shares, value=shares * 10.0))


def test_fund_changes_and_facts(db_path):
    q1, q2 = date(2026, 3, 31), date(2026, 6, 30)
    with session_scope(db_path) as s:
        add_fund(s, 1, "Fund A", q1, {"AAPL": 100, "MSFT": 100, "KO": 100})
        add_fund(s, 1, "Fund A", q2, {"AAPL": 150, "MSFT": 50, "NVDA": 10})
        add_fund(s, 2, "Fund B", q1, {"AAPL": 10})
        add_fund(s, 2, "Fund B", q2, {"AAPL": 20})
        s.add(InsiderTrade(accession="x", seq=0, symbol="AAPL", owner_name="A", code="P",
                           trade_date=date.today() - timedelta(days=5), value=1e6))
        s.add(InsiderTrade(accession="y", seq=0, symbol="AAPL", owner_name="B", code="P",
                           trade_date=date.today() - timedelta(days=5), value=2e6))
    with session_scope(db_path) as s:
        actions = {(c["fund"], c["symbol"]): c["action"] for c in sm.fund_changes(s)}
        assert actions[("Fund A", "AAPL")] == "added" and actions[("Fund A", "MSFT")] == "reduced"
        assert actions[("Fund A", "KO")] == "sold out" and actions[("Fund A", "NVDA")] == "new"
        facts = sm.smart_facts_all(s)
        assert facts["AAPL"]["funds_adding"] == ["Fund A", "Fund B"]
        assert facts["AAPL"]["insider_buyers"] == 2
        assert sm.smart_facts(s, "AAPL") == facts["AAPL"]
    ind = {"symbol": "AAPL", "price": 100.0, "pays_dividend": True, "smart": facts["AAPL"]}
    smart = [x for x in assess(ind, "long_term").signals if x.category == "smart_money"]
    assert {x.name for x in smart} == {"Insider buying", "Famous investors adding"}
    assert all(x.score > 0 for x in smart)


def test_promote_and_remove_universe_stock(ingestor, db_path):
    with session_scope(db_path) as s:
        s.add(Ticker(symbol="KO", name="Coca-Cola", market="US", currency="USD", on_watchlist=False))
        s.add(UniverseMember(universe="SP500", symbol="KO", name="Coca-Cola"))
    t = ingestor.add_ticker("KO")  # promoted, not re-validated
    assert t.on_watchlist
    ingestor.remove_ticker("KO", delete_data=False)
    with session_scope(db_path) as s:
        assert s.get(Ticker, "KO") is not None and not s.get(Ticker, "KO").on_watchlist
        assert universe_symbols(s, ["SP500"], include_benchmarks=False) == ["KO"]
        assert universe_symbols(s, ["WATCHLIST"]) == []
        assert memberships(s)["KO"] == ["SP500"]


def test_universe_prices_batch(ingestor, db_path):
    calls = []

    class Batch:
        name = "batch"

        def get_history_many(self, syms, start, end):
            calls.append((tuple(syms), start))
            idx = pd.bdate_range(start, end)
            return {x: PriceHistory(prices=pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 10.0,
                                                         "volume": 1e6}, index=idx)) for x in syms if x != "BAD"}

    ingestor.registry.providers_for = lambda cat, market: [Batch()]
    with session_scope(db_path) as s:
        for x in ("AAA", "BBB", "BAD"):
            s.add(Ticker(symbol=x, market="US", on_watchlist=False))
    errs = ingestor.update_universe_prices(["AAA", "BBB", "BAD"], batch=2)
    assert errs == {"BAD": "no data"} and len(calls) == 2
    calls.clear()
    assert ingestor.update_universe_prices(["AAA", "BBB"]) == {}
    assert calls == []  # already up to date


def _prices(s, sym, n=300, start=100.0, step=0.5):
    idx = pd.bdate_range(end=date.today(), periods=n)
    for i, d in enumerate(idx):
        c = start + step * i
        s.add(PriceDaily(symbol=sym, date=d.date(), open=c, high=c, low=c, close=c, volume=1e6, provider="t"))


def test_run_ideas_ranks_and_snapshots(db_path):
    with session_scope(db_path) as s:
        for sym, step in (("UP", 0.5), ("DOWN", -0.2), ("FLAT", 0.0)):
            s.add(Ticker(symbol=sym, name=sym, market="US", currency="USD", on_watchlist=False))
            s.add(UniverseMember(universe="SP500", symbol=sym, name=sym))
            _prices(s, sym, step=step)
    with session_scope(db_path) as s:
        r = run_ideas(s, {"universes": ["SP500"], "top_n": 2, "min_coverage": 0.0, "min_dollar_volume": 0})
        assert r["evaluated"] == 3
        assert r["picks"]["medium"][0] == "UP" and "DOWN" not in r["picks"]["medium"]
        assert s.scalar(select(IdeaSnapshot.symbol).where(IdeaSnapshot.profile == "medium",
                                                          IdeaSnapshot.rank == 1)) == "UP"
        assert len(s.scalars(select(SignalSnapshot)).all()) == 3 * len(PROFILES)
        # re-running the same day replaces, not duplicates
        run_ideas(s, {"universes": ["SP500"], "top_n": 2, "min_coverage": 0.0, "min_dollar_volume": 0})
        assert len(s.scalars(select(IdeaSnapshot).where(IdeaSnapshot.profile == "medium")).all()) <= 2


def test_performance_is_split_adjusted(db_path):
    with session_scope(db_path) as s:
        then = date.today() - timedelta(days=10)
        s.add_all([PriceDaily(symbol="X", date=then, close=100, provider="t"),
                   PriceDaily(symbol="X", date=date.today(), close=55, provider="t"),
                   Split(symbol="X", date=date.today() - timedelta(days=3), ratio=2.0, provider="t"),
                   PriceDaily(symbol="SPY", date=then, close=400, provider="t"),
                   PriceDaily(symbol="SPY", date=date.today(), close=420, provider="t")])
        row = IdeaSnapshot(snap_date=then, profile="medium", rank=1, symbol="X", score=1, verdict="Buy", price=100)
        p = performance(s, [row])["X"]
        assert p["change"] == pytest.approx(0.10) and p["benchmark_change"] == pytest.approx(0.05)


def test_run_phases_continues_after_failure():
    seen = []

    def ok(p):
        p("half", 0.5)
        return "fine"

    def bad(p):
        raise RuntimeError("boom")

    summary, errors = run_phases([("A", ok), ("B", bad), ("C", ok)], lambda m, f: seen.append(round(f, 2)),
                                 lambda: False)
    assert errors == {"B": "boom"} and len(summary) == 3 and summary[2] == "C: fine"
    assert seen == sorted(seen)  # progress only moves forward


def _locked_write(db_path):
    """What the job runner's progress callback does: a write on a second connection."""
    import sqlite3

    con = sqlite3.connect(str(db_path), timeout=0.2)
    try:
        con.execute("UPDATE jobs SET done = done")
        con.commit()
    finally:
        con.close()


def test_run_ideas_progress_not_blocked_by_own_writes(db_path):
    with session_scope(db_path) as s:
        for i in range(25):
            sym = f"S{i:02d}"
            s.add(Ticker(symbol=sym, name=sym, market="US", currency="USD", on_watchlist=False))
            s.add(UniverseMember(universe="SP500", symbol=sym, name=sym))
            _prices(s, sym)
    with session_scope(db_path) as s:
        r = run_ideas(s, {"universes": ["SP500"], "min_coverage": 0.0, "min_dollar_volume": 0},
                      progress=lambda m, f: _locked_write(db_path))
    assert r["evaluated"] == 25


def test_update_insiders_progress_not_blocked_over_weekend(db_path, monkeypatch):
    class Empty:
        def json(self):
            return {"hits": {"hits": [], "total": {"value": 0}}}

    monkeypatch.setenv("SEC_USER_AGENT", "Test test@example.com")
    monkeypatch.setattr(sm, "sec_get", lambda *a, **k: Empty())
    with session_scope(db_path) as s:  # 10 days always spans a Sat, Sun, Mon run
        r = sm.update_insiders(s, 10, [], progress=lambda m: _locked_write(db_path))
    assert r["days"] == 11
