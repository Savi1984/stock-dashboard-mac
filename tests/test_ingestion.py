from datetime import date, datetime

import pytest
from sqlalchemy import func, select

from db.models import Dividend, Filing, Fundamental, News, Note, NoteLink, PriceDaily, Split, Ticker
from db.session import session_scope
from ingestion.service import InvalidSymbol
from providers.base import NewsItem
from tests.conftest import TODAY, MockNews, MockPrices, days_ago


def count(db_path, model, symbol="AAPL"):
    with session_scope(db_path) as s:
        return s.scalar(select(func.count()).select_from(model).where(model.symbol == symbol))


def test_add_validates_symbol(ingestor):
    with pytest.raises(InvalidSymbol):
        ingestor.add_ticker("BADSYM")
    t = ingestor.add_ticker(" aapl ", keywords="Apple, iPhone")
    assert t.symbol == "AAPL" and t.name == "AAPL Corp" and t.market == "US"
    with pytest.raises(ValueError):
        ingestor.add_ticker("AAPL")


def test_backfill_stores_everything_with_provider(ingestor, db_path):
    ingestor.add_ticker("AAPL")
    res = ingestor.update("AAPL")
    assert res.ok == ["prices", "fundamentals", "news", "filings"] and res.skipped == ["social"]
    assert not res.failed
    assert count(db_path, PriceDaily) > 200
    assert count(db_path, Dividend) >= 1
    assert count(db_path, Fundamental) == 2
    assert count(db_path, Filing) == 1
    with session_scope(db_path) as s:
        assert set(s.scalars(select(PriceDaily.provider).distinct())) == {"mock_prices"}
        assert s.get(Ticker, "AAPL").last_updated_at is not None


def test_update_fetches_only_newer_data(ingestor, db_path):
    ingestor.add_ticker("AAPL")
    ingestor.update("AAPL")
    with session_scope(db_path) as s:
        s.execute(PriceDaily.__table__.delete().where(PriceDaily.date > date(2026, 10, 9)))
    MockPrices.calls.clear()
    ingestor.update("AAPL")
    assert MockPrices.calls == [("AAPL", date(2026, 10, 10), TODAY)]
    with session_scope(db_path) as s:
        assert s.scalar(select(func.max(PriceDaily.date))) == TODAY


def test_full_refresh_overwrites(ingestor, db_path):
    ingestor.add_ticker("AAPL")
    ingestor.update("AAPL")
    with session_scope(db_path) as s:
        s.add(PriceDaily(symbol="AAPL", date=date(2000, 1, 3), close=1.0, provider="stale"))
    ingestor.update("AAPL", full=True)
    with session_scope(db_path) as s:
        assert s.get(PriceDaily, ("AAPL", date(2000, 1, 3))) is None


def test_split_stored(ingestor, db_path):
    MockPrices.split_on = {"AAPL": (date(2026, 6, 10), 4.0)}
    ingestor.add_ticker("AAPL")
    ingestor.update("AAPL")
    with session_scope(db_path) as s:
        assert s.get(Split, ("AAPL", date(2026, 6, 10))).ratio == 4.0


def test_failure_recorded_per_category(ingestor):
    ingestor.add_ticker("AAPL")
    MockPrices.fail_symbols = {"AAPL"}
    res = ingestor.update("AAPL")
    assert "prices" in res.errors and "fundamentals" in res.ok


def test_news_dedup_by_url_and_provider_id(ingestor, db_path):
    ingestor.add_ticker("AAPL")
    MockNews.batch = [
        NewsItem("A", "https://n/a", days_ago(1), provider_item_id="1"),
        NewsItem("A again", "https://n/a", days_ago(1)),
        NewsItem("A mirror", "https://n/a?utm=x", days_ago(1), provider_item_id="1"),
        NewsItem("B", "https://n/b", days_ago(2), provider_item_id="2"),
    ]
    ingestor.update("AAPL")
    ingestor.update("AAPL")
    assert count(db_path, News) == 2


def test_retention_keeps_important_and_linked(ingestor, db_path):
    ingestor.add_ticker("AAPL")
    with session_scope(db_path) as s:
        old = days_ago(200)
        s.add_all([
            News(symbol="AAPL", headline="old", url="https://n/old", published_at=old, provider="m"),
            News(symbol="AAPL", headline="old*", url="https://n/imp", published_at=old, provider="m",
                 important=True),
            News(symbol="AAPL", headline="old linked", url="https://n/lnk", published_at=old, provider="m"),
            News(symbol="AAPL", headline="new", url="https://n/new", published_at=days_ago(5), provider="m"),
        ])
        s.flush()
        linked = s.scalar(select(News.id).where(News.url == "https://n/lnk"))
        note = Note(symbol="AAPL", body="x")
        s.add(note)
        s.flush()
        s.add(NoteLink(note_id=note.id, item_type="news", item_id=linked))
    ingestor.prune("AAPL")
    with session_scope(db_path) as s:
        assert set(s.scalars(select(News.headline))) == {"old*", "old linked", "new"}


def test_delete_data_optionally_keeps_notes(ingestor, db_path):
    ingestor.add_ticker("AAPL")
    ingestor.update("AAPL")
    with session_scope(db_path) as s:
        s.add(Note(symbol="AAPL", body="thesis"))
    ingestor.delete_data("AAPL")
    assert count(db_path, PriceDaily) == 0 and count(db_path, Fundamental) == 0
    assert count(db_path, Note) == 1
    ingestor.delete_data("AAPL", include_notes=True)
    assert count(db_path, Note) == 0
    with session_scope(db_path) as s:
        assert s.get(Ticker, "AAPL") is not None  # still on the watchlist


def test_remove_ticker_keep_data(ingestor, db_path):
    ingestor.add_ticker("AAPL")
    ingestor.update("AAPL")
    ingestor.remove_ticker("AAPL", delete_data=False)
    with session_scope(db_path) as s:
        assert s.get(Ticker, "AAPL") is None
    assert count(db_path, PriceDaily) > 0


def test_sgx_ticker_routed_to_sgx_filings(ingestor, db_path):
    ingestor.add_ticker("D05.SI")
    ingestor.update("D05.SI")
    with session_scope(db_path) as s:
        assert set(s.scalars(select(Filing.provider).where(Filing.symbol == "D05.SI"))) == {"sgx_only"}


def test_key_numbers(ingestor, db_path):
    from analytics.valuation import key_numbers

    ingestor.add_ticker("AAPL")
    ingestor.update("AAPL")
    with session_scope(db_path) as s:
        k = key_numbers(s, "AAPL")
    assert k.price == 100.0
    assert k.pe == pytest.approx(20.0)
    assert k.dividend_yield == pytest.approx(0.01)  # one 1.0 dividend in the last year


def test_pe_series_with_db_dates(ingestor, db_path):
    from analytics.adjust import adjust
    from analytics.data import load_fundamentals, load_prices
    from analytics.valuation import pe_series

    ingestor.add_ticker("AAPL")
    ingestor.update("AAPL")
    with session_scope(db_path) as s:
        pe = pe_series(adjust(load_prices(s, "AAPL")), load_fundamentals(s, "AAPL")).dropna()
    assert not pe.empty and pe.iloc[-1] == pytest.approx(20.0)
