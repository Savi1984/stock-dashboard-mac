"""Colombo Stock Exchange support: symbols, calendar, the CSE adapter and LKR FX. No network."""
from datetime import date, datetime

import pandas as pd
import pytest
from sqlalchemy import select

from db.models import FxRate, Ticker
from db.session import session_scope
from ingestion.service import Ingestor
from providers import cse as cse_mod
from providers.base import FundamentalRow, PriceHistory, PriceProvider, Provider
from providers.cse import CseProvider, _bars
from providers.markets import cse_code, market_for_symbol, market_holidays, normalize_symbol
from providers.registry import Registry
from providers.yfinance_provider import _drop_stale_tail
from tests.conftest import TODAY


# ---------------------------------------------------------------- symbols and calendar
@pytest.mark.parametrize("typed,expected", [
    ("JKH.N0000", "JKH-N0000.CM"), ("jkh-n0000.cm", "JKH-N0000.CM"), ("JKH.CM", "JKH-N0000.CM"),
    ("JKH CSE", "JKH-N0000.CM"), ("CSE:JKH", "JKH-N0000.CM"), ("COMB.X0000", "COMB-X0000.CM"),
    # not CSE: plain tickers, US share classes, tickers that merely end in CM
    ("AAPL", "AAPL"), ("BRK.B", "BRK.B"), ("ABCM", "ABCM"), ("D05.SI", "D05.SI"), ("700", "0700.HK"),
])
def test_normalize_cse_symbols(typed, expected):
    assert normalize_symbol(typed) == expected


def test_cse_routing_and_code():
    assert market_for_symbol("JKH-N0000.CM") == "CSE"
    assert cse_code("JKH-N0000.CM") == "JKH.N0000"


def test_poya_day_is_a_cse_holiday():
    # Medin Poya, Monday 2 March 2026: the CSE is closed
    assert date(2026, 3, 2) in market_holidays("CSE", date(2026, 3, 1), date(2026, 3, 6))
    assert date(2026, 3, 2) not in market_holidays("US", date(2026, 3, 1), date(2026, 3, 6))


# ---------------------------------------------------------------- CSE responses
def _ms(d: str) -> int:
    """Midnight Colombo time, as the CSE sends it."""
    return int(pd.Timestamp(d, tz="Asia/Colombo").tz_convert("UTC").timestamp() * 1000)


CHART = {"chartData": [{"t": _ms("2026-03-02"), "h": 21.0, "l": 20.0, "p": 20.5, "q": 1000, "o": None},
                       {"t": _ms("2026-03-03"), "h": 21.5, "l": 20.4, "p": 21.0, "q": 2000, "o": None}]}
SUMMARY = {"reqSymbolInfo": {"id": 297, "symbol": "JKH.N0000", "name": "JOHN KEELLS HOLDINGS PLC",
                             "marketCap": 3.3e11, "quantityIssued": 1.7e10, "p12HiPrice": 23.4,
                             "p12LowPrice": 17.5, "lastTradedPrice": 21.0},
           "reqSymbolBetaInfo": {"triASIBetaValue": 1.0}}
PROFILE = {"reqComSumInfo": [{"sector": "Capital Goods"}]}
ANNOUNCEMENTS = {"reqCompanyAnnouncement": [
    {"announcementId": 39867, "type": "new", "announcementCategory": "CASH DIVIDEND",
     "dateOfAnnouncement": "02 Mar 2026", "createdDate": _ms("2026-03-02")},
    {"announcementId": 39000, "type": "new", "announcementCategory": "DEALINGS BY DIRECTORS",
     "dateOfAnnouncement": "20 Feb 2026", "createdDate": _ms("2026-02-20")},
    {"announcementId": 38000, "type": "new", "announcementCategory": "CORPORATE DISCLOSURE",
     "dateOfAnnouncement": "10 Feb 2026", "createdDate": _ms("2026-02-10")},
    {"announcementId": 12000, "type": "old", "announcementCategory": "CASH DIVIDEND",  # before the cut-off
     "dateOfAnnouncement": "05 Jan 2025", "createdDate": _ms("2025-01-05")},
]}
DETAILS = {
    39867: {"reqBaseAnnouncement": {"dType": "CashDividendWithDates", "remarks": "Interim dividend",
                                    "votingDivPerShare": 0.25, "nonVotingDivPerShare": 0.2, "xd": "03 Mar 2026"},
            "reqAnnouncementDocs": [{"fileUrl": "cmt/portal/JKH - Dividend Letter_1.pdf",
                                     "baseUrl": "https://cdn.cse.lk/"}]},
    39000: {"reqBaseAnnouncement": {"remarks": None}, "reqAnnouncementDocs": []},
}
GENERAL = {38000: {"reqBaseAnnouncement": {"remarks": "Change in board committees"},
                   "reqAnnouncementDocs": [{"fileUrl": "cmt/portal/board.pdf", "baseUrl": "https://cdn.cse.lk/"}]}}
ASPI = [{"d": _ms("2026-03-02") + 5 * 3600_000, "v": 21000.5}, {"d": _ms("2026-03-03") + 5 * 3600_000, "v": 21100.0}]


class StubYahoo:
    def __init__(self):
        self.calls = []

    def get_history(self, symbol, start, end):
        self.calls.append((start, end))
        idx = pd.to_datetime(["2026-02-26", "2026-02-27", "2026-03-02"])  # last day overlaps the CSE window
        close = pd.Series([19.0, 19.5, 99.0], index=idx)
        prices = pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 10.0})
        return PriceHistory(prices=prices, dividends=pd.Series({pd.Timestamp("2026-02-26"): 0.1}),
                            splits=pd.Series(dtype=float))

    def get_fundamentals(self, symbol):
        return [FundamentalRow(date(2026, 9, 30), "quarterly", "Diluted EPS", 0.5),
                FundamentalRow(TODAY, "snapshot", "beta", 9.9),           # replaced by the CSE's
                FundamentalRow(TODAY, "snapshot", "returnOnEquity", 0.1)]  # kept


@pytest.fixture
def cse(monkeypatch):
    calls = []

    def post(self, endpoint, data):
        calls.append(endpoint)
        if endpoint == "companyInfoSummery":
            return SUMMARY if data["symbol"] == "JKH.N0000" else {"reqSymbolInfo": None}
        if endpoint == "getAnnouncementById":
            return DETAILS.get(int(data["announcementId"]), {})  # general ones: empty (HTTP 204)
        if endpoint == "getGeneralAnnouncementById":
            return GENERAL[int(data["announcementId"])]
        return {"companyChartDataByStock": CHART, "companyProfile": PROFILE, "chartData": ASPI,
                "getAnnouncementByCompany": ANNOUNCEMENTS}[endpoint]

    monkeypatch.setattr(cse_mod._CseBase, "_post", post)
    monkeypatch.setattr(cse_mod, "_ids", {})
    monkeypatch.setattr(cse_mod, "_details", {})
    p = CseProvider({"retries": 0})
    p._yf = StubYahoo()
    p.endpoint_calls = calls
    return p


def test_bars_use_colombo_dates_and_drop_a_partial_session():
    df = _bars(CHART["chartData"], now=datetime(2026, 3, 4, 10, 0))
    assert list(df.index) == [pd.Timestamp("2026-03-02"), pd.Timestamp("2026-03-03")]
    assert df["open"].isna().all() and df.loc["2026-03-03", "close"] == 21.0
    during = _bars(CHART["chartData"], now=datetime(2026, 3, 3, 11, 0))  # 3 March still trading
    assert list(during.index) == [pd.Timestamp("2026-03-02")]


def test_history_joins_yahoo_before_the_cse_window(cse):
    hist = cse.get_history("JKH-N0000.CM", date(2026, 2, 1), date(2026, 3, 3))
    closes = hist.prices["close"]
    assert closes.to_dict() == {pd.Timestamp("2026-02-26"): 19.0, pd.Timestamp("2026-02-27"): 19.5,
                                pd.Timestamp("2026-03-02"): 20.5, pd.Timestamp("2026-03-03"): 21.0}
    # Yahoo's dividend plus the one announced on the CSE (voting shares' amount)
    assert hist.dividends.to_dict() == {pd.Timestamp("2026-02-26"): 0.1, pd.Timestamp("2026-03-03"): 0.25}


def test_incremental_update_inside_the_window_skips_yahoo(cse):
    hist = cse.get_history("JKH-N0000.CM", date(2026, 3, 3), date(2026, 3, 3))
    assert list(hist.prices.index) == [pd.Timestamp("2026-03-03")]
    assert hist.dividends.to_dict() == {pd.Timestamp("2026-03-03"): 0.25}
    assert cse._yf.calls == []
    cse.get_history("JKH-N0000.CM", date(2026, 3, 3), date(2026, 3, 3))
    assert cse.endpoint_calls.count("getAnnouncementById") == 1  # details are cached


def test_dividend_amount_follows_the_share_class():
    detail = DETAILS[39867]["reqBaseAnnouncement"]
    assert cse_mod.dividend_from(detail, "N") == (pd.Timestamp("2026-03-03"), 0.25)
    assert cse_mod.dividend_from(detail, "X") == (pd.Timestamp("2026-03-03"), 0.2)
    assert cse_mod.dividend_from({"xd": None, "votingDivPerShare": 1.0}) is None


def test_announcements_become_filings_with_pdf_links(cse):
    p = cse_mod.CseAnnouncementsProvider({"retries": 0})
    items = p.get_filings("JKH-N0000.CM", datetime(2026, 2, 1))
    assert [i.type for i in items] == ["Cash dividend", "Dealings by directors", "Corporate disclosure"]
    assert items[0].title == "Cash dividend: Interim dividend"
    assert items[2].title == "Corporate disclosure: Change in board committees"  # via the general endpoint
    assert items[2].url == "https://cdn.cse.lk/cmt/portal/board.pdf"
    assert items[0].url == "https://cdn.cse.lk/cmt/portal/JKH%20-%20Dividend%20Letter_1.pdf"
    assert items[1].url.endswith("symbol=JKH.N0000&announcement=39000")  # no document: unique page link
    assert items[0].provider_item_id == "39867"


def test_aspi_index_history(cse):
    hist = cse.get_history("^ASPI.CM", date(2026, 3, 1), date(2026, 3, 3))
    assert hist.prices["close"].to_dict() == {pd.Timestamp("2026-03-02"): 21000.5, pd.Timestamp("2026-03-03"): 21100.0}
    assert cse.validate("^ASPI.CM").name == "All Share Price Index"
    assert normalize_symbol("^ASPI.CM") == "^ASPI.CM" and market_for_symbol("^ASPI.CM") == "CSE"


def test_largest_listings_takes_voting_shares_by_market_cap(monkeypatch):
    rows = [{"symbol": f"S{i:02d}.N0000", "name": f"CO {i} PLC", "marketCap": 1e9 * i} for i in range(1, 41)]
    rows.append({"symbol": "BIG.X0000", "name": "NON VOTING PLC", "marketCap": 1e15})

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"reqTradeSummery": rows}

    monkeypatch.setattr(cse_mod.requests, "post", lambda *a, **k: Resp())
    out = cse_mod.largest_listings(30)
    assert len(out) == 30 and out[0]["symbol"] == "S40-N0000.CM" and out[0]["name"] == "Co 40 PLC"
    assert all(not x["symbol"].startswith("BIG") for x in out)


def test_benchmark_per_market():
    from ingestion.universe import benchmark_for

    assert benchmark_for("JKH-N0000.CM") == "^ASPI.CM"
    assert benchmark_for("0700.HK") == "2800.HK" and benchmark_for("D05.SI") == "ES3.SI"
    assert benchmark_for("AAPL") == "SPY"


# ---------------------------------------------------------------- screening universe routing
class BatchPrices(Provider, PriceProvider):
    name = "batch"
    asked: list = []

    def get_history(self, symbol, start, end):
        return self.get_history_many([symbol], start, end)[symbol]

    def get_history_many(self, symbols, start, end):
        BatchPrices.asked += list(symbols)
        idx = pd.bdate_range(start, end)
        close = pd.Series(10.0, index=idx)
        frame = pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 1.0})
        return {s: PriceHistory(prices=frame) for s in symbols}


class CsePrices(BatchPrices):
    name = "cse_like"
    single: list = []

    def get_history(self, symbol, start, end):
        CsePrices.single.append(symbol)
        idx = pd.bdate_range(start, end)
        close = pd.Series(20.0, index=idx)
        return PriceHistory(prices=pd.DataFrame({"open": close, "high": close, "low": close, "close": close,
                                                 "volume": 1.0}))

    get_history_many = None  # no batch download


def test_universe_prices_route_cse_symbols_to_their_own_provider(db_path):
    BatchPrices.asked, CsePrices.single = [], []
    reg = Registry(sources={"prices": [{"name": "cse_like", "enabled": True, "retries": 0, "markets": ["CSE"]},
                                       {"name": "batch", "enabled": True, "retries": 0, "markets": ["ALL"]}]},
                   classes={"batch": BatchPrices, "cse_like": CsePrices})
    ing = Ingestor(registry=reg, settings={"history_years": 1, "ideas": {"history_years": 1}}, db_path=db_path,
                   today=lambda: TODAY)
    with session_scope(db_path) as s:
        s.add(Ticker(symbol="AAA", market="US", on_watchlist=False))
        s.add(Ticker(symbol="JKH-N0000.CM", market="CSE", on_watchlist=False))
    assert ing.update_universe_prices(["AAA", "JKH-N0000.CM"]) == {}
    assert BatchPrices.asked == ["AAA"] and CsePrices.single == ["JKH-N0000.CM"]
    with session_scope(db_path) as s:
        from db.models import PriceDaily
        rows = dict(s.execute(select(PriceDaily.symbol, PriceDaily.provider).distinct()).all())
    assert rows == {"AAA": "batch", "JKH-N0000.CM": "cse_like"}


def test_validate_profile_and_unknown_symbol(cse):
    info = cse.validate("JKH-N0000.CM")
    assert (info.name, info.exchange, info.currency) == ("John Keells Holdings PLC", "CSE", "LKR")
    assert (info.sector, info.industry) == ("Industrials", "Capital Goods")
    assert cse.validate("NOPE-N0000.CM") is None


def test_fundamentals_combine_live_cse_figures_with_yahoo_statements(cse):
    rows = {(r.period_type, r.metric): r.value for r in cse.get_fundamentals("JKH-N0000.CM")}
    assert rows[("snapshot", "marketCap")] == 3.3e11 and rows[("snapshot", "beta")] == 1.0
    assert rows[("quarterly", "Diluted EPS")] == 0.5 and rows[("snapshot", "returnOnEquity")] == 0.1


def test_yahoo_cse_history_is_cut_at_the_last_traded_day():
    idx = pd.to_datetime(["2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20"])
    df = pd.DataFrame({"Close": [22.0, 22.6, 22.6, 22.6], "Volume": [5.0, 7.0, 0.0, 0.0]}, index=idx)
    assert list(_drop_stale_tail(df, "JKH-N0000.CM").index) == list(idx[:2])
    assert len(_drop_stale_tail(df, "AAPL")) == 4  # other markets untouched


# ---------------------------------------------------------------- FX: LKR via USD
class FxPrices(Provider, PriceProvider):
    name = "fx"
    RATES = {"USDSGD=X": 1.30, "USDLKR=X": 325.0}

    def get_history(self, symbol, start, end):
        idx = pd.bdate_range(start, end)
        if symbol == "LKRSGD=X":  # Yahoo has a single day for this cross
            idx = idx[-1:]
            close = pd.Series(0.0038, index=idx)
        else:
            close = pd.Series(self.RATES[symbol], index=idx)
        return PriceHistory(prices=pd.DataFrame({"open": close, "high": close, "low": close, "close": close,
                                                 "volume": 0.0}))


def test_thin_fx_cross_is_built_from_usd_pairs(db_path):
    reg = Registry(sources={"prices": [{"name": "fx", "enabled": True, "retries": 0, "markets": ["FX"]}]},
                   classes={"fx": FxPrices})
    ing = Ingestor(registry=reg, settings={"history_years": 0.1}, db_path=db_path, today=lambda: TODAY)
    with session_scope(db_path) as s:
        s.add(Ticker(symbol="JKH-N0000.CM", currency="LKR", market="CSE"))
    assert ing.update_fx("SGD") == {}
    with session_scope(db_path) as s:
        rows = s.execute(select(FxRate.rate, FxRate.provider).where(FxRate.base == "LKR")).all()
    assert len(rows) > 20
    assert rows[0].rate == pytest.approx(1.30 / 325.0) and rows[0].provider == "fx via USD"
