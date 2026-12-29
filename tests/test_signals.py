import numpy as np
import pandas as pd
import pytest

from analytics.indicators import atr, rsi
from analytics.signals import PROFILES, assess, record_history, rules, suggest_levels
from db.models import SignalHistory
from db.session import session_scope


def base_ind(**kw):
    ind = {"symbol": "X", "sector": "Technology", "price": 100.0, "pays_dividend": False}
    ind.update(kw)
    return ind


def test_rsi_extremes():
    up = pd.Series(np.arange(1, 60, dtype=float))
    assert rsi(up).iloc[-1] == pytest.approx(100.0)
    down = pd.Series(np.arange(60, 1, -1, dtype=float))
    assert rsi(down).iloc[-1] == pytest.approx(0.0)


def test_atr_constant_range():
    n = 40
    close = pd.Series(100.0, index=range(n))
    assert atr(close + 1, close - 1, close).iloc[-1] == pytest.approx(2.0)


def test_uptrend_is_buy_setup_for_swing_but_stretched_valuation_trims_long_term():
    ind = base_ind(sma50=95, sma200=85, dist_sma200=100 / 85 - 1, golden=True, cross_days=200,
                   rsi14=60, mom_12_1=0.3, ret_3m=0.12, vol20=0.25, atr14=2.0,
                   pe=40, pe_pct=0.95, pe_hist_now=40, pe_p30=20, pe_p80=32, pe_hist_years=5,
                   w52_pos=0.95, w52_low=70, w52_high=101)
    swing = assess(ind, "medium")
    lt = assess(ind, "long_term")
    assert swing.verdict == "Buy setup"
    assert lt.score < swing.score
    assert lt.levels["buy_below"] == pytest.approx(50.0)  # P/E 40 -> 20 halves the price
    assert swing.levels["stop"] == pytest.approx(96.0) and swing.levels["target"] == pytest.approx(108.0)


def test_dividend_profile():
    ind = base_ind(pays_dividend=True, **{"yield": 0.06}, yield_pct=0.9, yield_p20=0.03, yield_p70=0.05,
                   yield_hist_years=10, ttm_div=6.0, div_cagr5=0.07, div_cut=False, payoutRatio=0.5)
    a = assess(ind, "dividend")
    assert a.verdict == "Accumulate"
    assert a.levels["buy_below"] == pytest.approx(120.0) and a.levels["sell_above"] == pytest.approx(200.0)
    cut = assess(base_ind(pays_dividend=True, div_cut=True, payoutRatio=1.2), "dividend")
    assert cut.verdict == "Trim / review"
    assert assess(base_ind(), "dividend").score < 0  # no dividend at all


def test_margin_profile_penalises_volatility():
    calm = base_ind(sma200=90, dist_sma200=0.11, golden=True, mom_12_1=0.2, ret_3m=0.1, rsi14=55, vol20=0.15)
    wild = dict(calm, vol20=0.8, maxdd_1y=-0.5)
    assert assess(calm, "short").score > assess(wild, "short").score
    _, notes = suggest_levels(dict(calm, atr14=3.0), "short")
    assert any("margin" in n.lower() for n in notes)


def test_financials_skip_debt_rule():
    sigs = rules(base_ind(sector="Financial Services", debtToEquity=900))
    assert not [s for s in sigs if s.name == "Debt"]


def test_profiles_cover_all_categories_used_by_rules():
    ind = base_ind(pe=None, rsi14=50, vol20=0.3, w52_pos=0.5, w52_low=1, w52_high=2)
    cats = {s.category for s in rules(ind)}
    assert cats <= set().union(*(p.weights for p in PROFILES.values()))


def test_history_only_on_change(db_path):
    ind = base_ind(rsi14=20)
    with session_scope(db_path) as s:
        r = {k: assess(ind, k) for k in PROFILES}
        assert record_history(s, r) == len(PROFILES)
        assert record_history(s, r) == 0
        r["medium"].verdict = "Sell / avoid"
        assert record_history(s, r) == 1
        assert s.query(SignalHistory).count() == len(PROFILES) + 1


def test_evaluate_after_update(ingestor, db_path):
    from analytics.signals import evaluate

    ingestor.add_ticker("AAPL")
    ingestor.update("AAPL")
    with session_scope(db_path) as s:
        res = evaluate(s, "AAPL")
        assert set(res) == set(PROFILES)
        assert s.query(SignalHistory).count() == len(PROFILES)  # recorded by the update
