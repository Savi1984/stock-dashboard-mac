from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select

from analytics import forecast as fc
from analytics.industries import as_of, consumer_health_from, sector_phase
from analytics.trends import keyword_pattern, momentum, rising_terms, theme_frame, update_theme_stats
from db.models import ForecastLog, News, PriceDaily, SectorPhaseHistory, ThemeStat
from db.session import session_scope


def _monthly(values, end="2026-09-01", freq="MS"):
    return pd.Series(values, index=pd.date_range(end=end, periods=len(values), freq=freq), dtype=float)


def _consumer(spend_growth, delinquency_change, credit_growth=0.04, sentiment_change=0.0):
    n = 30
    spend = _monthly(100 * (1 + spend_growth) ** (np.arange(n) / 12))
    return {"RSAFS": spend, "PCE": spend,
            "REVOLSL": _monthly(100 * (1 + credit_growth) ** (np.arange(n) / 12)),
            "DRCCLACBS": _monthly(np.linspace(3.0, 3.0 + delinquency_change * 2.5, 10), end="2026-04-01", freq="QS"),
            "UMCSENT": _monthly(70 * (1 + sentiment_change) ** (np.arange(n) / 12))}


def test_consumer_health_labels():
    strong = consumer_health_from(_consumer(0.06, -0.3, sentiment_change=0.1))
    weak = consumer_health_from(_consumer(-0.02, 0.6, credit_growth=-0.03, sentiment_change=-0.2))
    assert strong["label"] == "Strong" and weak["label"] == "Weak"
    assert any("delinquency" in r["text"] for r in weak["reasons"])
    phase, reasons = sector_phase({}, None, weak | {"trend": "weakening"})
    assert phase == "Downturn" and "Consumer health is weak" in reasons[0]["text"]


def test_release_lag_hides_unpublished_data():
    series = {"UNRATE": _monthly(range(1, 13), end="2026-09-01")}
    seen = as_of(series, pd.Timestamp("2026-10-01"))["UNRATE"]
    assert seen.index[-1] == pd.Timestamp("2026-08-01")  # September's figure is published in October (35-day lag)


def _news(s, when, headline, symbol="MARKET"):
    s.add(News(symbol=symbol, headline=headline, url=f"https://x/{abs(hash((headline, when)))}", published_at=when,
               provider="t"))


def _prices(s, sym, end, n=200, step=0.0):
    for i, d in enumerate(pd.bdate_range(end=end, periods=n)):
        c = 100 * (1 + step) ** i
        s.add(PriceDaily(symbol=sym, date=d.date(), open=c, high=c, low=c, close=c, volume=1e6, provider="t"))


def test_theme_mentions_baskets_and_momentum(db_path):
    today = date(2026, 10, 21)  # a Wednesday
    themes = [{"name": "Uranium", "keywords": ["uranium", "nuclear"], "tickers": ["CCJ"]},
              {"name": "Dull", "keywords": ["spreadsheet"], "tickers": ["DULL"]}]
    with session_scope(db_path) as s:
        _prices(s, "SPY", today, step=0.0)
        _prices(s, "CCJ", today, step=0.004)  # rising faster than SPY
        _prices(s, "DULL", today, step=-0.001)
        for w in range(12):
            day = datetime.combine(today - timedelta(weeks=w + 1), datetime.min.time())
            for k in range(10):
                _news(s, day + timedelta(minutes=k), f"Markets wrap {w} {k}")
            if w < 4:
                for k in range(4):
                    _news(s, day + timedelta(hours=1, minutes=k), f"Nuclear power deals multiply {w} {k}")
    with session_scope(db_path) as s:
        assert update_theme_stats(s, themes, weeks=13, today=today) == 26
    with session_scope(db_path) as s:
        stats = theme_frame(s)
        m = momentum(stats, today).set_index("theme")
    assert m.loc["Uranium", "excess_12w"] > 0 > m.loc["Dull", "excess_12w"]
    assert m.loc["Uranium", "mentions_4w"] == 16 and m.loc["Uranium", "buzz"] > 5
    assert m.loc["Uranium", "outlook"] in ("Accelerating", "Steady")
    assert keyword_pattern(["AI"]).search("Big AI deal") and not keyword_pattern(["AI"]).search("Said the CFO")


def test_rising_terms(db_path):
    today = date(2026, 10, 21)
    with session_scope(db_path) as s:
        for d in range(1, 60):
            _news(s, datetime.combine(today - timedelta(days=d), datetime.min.time()), f"Fed holds rates steady day {d}")
        for k in range(5):
            _news(s, datetime.combine(today - timedelta(days=1), datetime.min.time()) + timedelta(minutes=k),
                  f"Quantum computing stocks soar on breakthrough {k}")
    with session_scope(db_path) as s:
        terms = rising_terms(s, [], today=today)
    assert "quantum computing" in set(terms["term"])
    assert "rates steady" not in set(terms["term"])


def _stock(s, sym, closes, end):
    for d, c in zip(pd.bdate_range(end=end, periods=len(closes)), closes):
        s.add(PriceDaily(symbol=sym, date=d.date(), open=c, high=c * 1.01, low=c * 0.99, close=c, volume=1e6,
                         provider="t"))


def test_base_rates_outlook_log_and_resolve(db_path):
    from analytics.backtest import load_stock_data

    end = date(2026, 10, 16)
    rng = np.random.default_rng(3)
    with session_scope(db_path) as s:
        for i in range(8):
            _stock(s, f"S{i}", 50 * np.exp(np.cumsum(0.0004 + 0.015 * rng.standard_normal(900))), end)
    with session_scope(db_path) as s:
        data = {f"S{i}": load_stock_data(s, f"S{i}") for i in range(8)}
    recs = fc.build_base_rates(data, {}, pd.Timestamp("2024-06-01"), pd.Timestamp(end))
    assert not recs.empty and set(recs["horizon"]) <= set(fc.HORIZONS) and set(recs["econ"]) == {"unknown"}
    # forward returns only use prices after the scoring date: the latest month-ends have no 12m outcome yet
    assert recs[recs["horizon"] == "12m"]["ret"].notna().all()
    table = fc.summarise(recs)
    with session_scope(db_path) as s:
        fc.store_base_rates(s, table, end)
    big = table[(table["econ"] == "any") & (table["n"] >= fc.MIN_SAMPLES)].iloc[0]
    score = {b[2]: (b[0] + b[1]) / 2 for b in fc.BANDS}[big["band"]]
    with session_scope(db_path) as s:
        out = fc.stock_outlook(s, max(min(score, 1.5), -1.5), big["profile"], "Mid")
        o = out[big["horizon"]]
        assert o["enough"] and "any economy" in o["basis"] and o["p10"] <= o["p50"] <= o["p90"]
        assert fc.log_stock_forecast(s, "S0", big["profile"], score, "Mid", out, 50.0, today=date(2026, 6, 1)) >= 1
        assert fc.log_stock_forecast(s, "S0", big["profile"], score, "Mid", out, 50.0, today=date(2026, 6, 3)) == 0
    with session_scope(db_path) as s:
        assert fc.resolve_due(s, today=end) >= 1
        f = s.scalars(select(ForecastLog).where(ForecastLog.resolved_on.is_not(None))).first()
        assert f.outcome is not None and f.hit_direction is not None
        tr = fc.track_record(s)
        assert tr["resolved"] >= 1 and tr["stock"] is not None


def test_sector_phase_odds(db_path):
    seq = ["Early", "Early", "Mid", "Mid", "Mid", "Late", "Late", "Downturn", "Downturn", "Early", "Mid", "Mid"]
    with session_scope(db_path) as s:
        for k, sector in enumerate(("Energy", "Utilities")):
            for i, ph in enumerate(seq):
                s.add(SectorPhaseHistory(market="US", sector=sector, month=date(2024, 1 + i, 28), phase=ph))
    with session_scope(db_path) as s:
        pooled, per = fc.phase_odds(s, months_ahead=1)
    o = fc.sector_outlook("Late", "Energy", pooled, per)
    assert o["basis"] == "all sectors' history" and set(o["probs"]) == {"Late", "Downturn"}
    assert o["probs"]["Late"] == pytest.approx(0.5)
    assert fc.sector_outlook(None, "Energy", pooled, per) is None


def test_band_of():
    assert fc.band_of(-1.2) == "≤ -0.8" and fc.band_of(0.05) == "0 to 0.4" and fc.band_of(1.9) == "≥ 0.8"


def test_theme_stats_table_keyed_by_week(db_path):
    with session_scope(db_path) as s:
        s.merge(ThemeStat(theme="X", week=date(2026, 10, 5), mentions=1, headlines=10))
        s.merge(ThemeStat(theme="X", week=date(2026, 10, 5), mentions=2, headlines=12))
    with session_scope(db_path) as s:
        assert s.get(ThemeStat, ("X", date(2026, 10, 5))).mentions == 2
