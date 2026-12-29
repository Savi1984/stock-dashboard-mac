from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from analytics.backtest import Params, indicators_at, load_stock_data, metrics, rebalance_dates, run
from analytics.signals import THRESHOLD, assess, rules
from db.models import Dividend, Fundamental, PriceDaily, Split
from db.session import session_scope

END = date(2026, 10, 16)


def _wave(n: int, seed: int, drift: float = 0.0004) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return 50 * np.exp(np.cumsum(drift + 0.015 * rng.standard_normal(n)))


def _store(s, sym, closes, end=END, divs=(), splits=(), eps=None):
    idx = pd.bdate_range(end=end, periods=len(closes))
    for d, c in zip(idx, closes):
        s.add(PriceDaily(symbol=sym, date=d.date(), open=c, high=c * 1.01, low=c * 0.99, close=c, volume=1e6,
                         provider="t"))
    for d, a in divs:
        s.add(Dividend(symbol=sym, ex_date=d, amount=a, provider="t"))
    for d, r in splits:
        s.add(Split(symbol=sym, date=d, ratio=r, provider="t"))
    for pe_end, v in (eps or []):
        s.add(Fundamental(symbol=sym, period_end=pe_end, period_type="quarterly", metric="Diluted EPS", value=v,
                          provider="t"))
    return idx


def _quarters(first: date, n: int, value: float):
    return [(first + timedelta(days=91 * i), value * (1 + 0.01 * i)) for i in range(n)]


SCALE_FREE = ("rsi14", "dist_sma200", "ret_1m", "ret_3m", "ret_12m", "mom_12_1", "vol20", "maxdd_1y", "w52_pos",
              "golden", "cross_days", "yield_pct", "pays_dividend", "eps_negative", "bars")


def test_no_look_ahead_indicators_match_truncated_history(db_path):
    """Indicators on day D from the full history equal those from data that ended on D (FR-47, NFR-11)."""
    closes = _wave(1500, 1)
    d = pd.bdate_range(end=END, periods=1500)[1100]
    later = d + pd.Timedelta(days=40)
    divs = [(dd.date(), 0.3) for dd in pd.date_range(end=END, periods=24, freq="QS")]
    with session_scope(db_path) as s:
        _store(s, "FULL", closes, divs=divs, splits=[(later.date(), 2.0)])
        n_cut = 1101
        _store(s, "CUT", closes[:n_cut], end=d.date(), divs=[x for x in divs if pd.Timestamp(x[0]) <= d])
    with session_scope(db_path) as s:
        full, cut = load_stock_data(s, "FULL"), load_stock_data(s, "CUT")
    a, b = indicators_at(full, d), indicators_at(cut, d)
    for k in SCALE_FREE:
        assert a.get(k) == pytest.approx(b.get(k), rel=1e-9, abs=1e-12), k
    # absolute price levels differ only by the later 2:1 split
    assert a["price"] * 2 == pytest.approx(b["price"])
    assert a["atr14"] / a["price"] == pytest.approx(b["atr14"] / b["price"])


def test_pe_uses_only_published_earnings(db_path):
    closes = np.full(1500, 100.0)
    first = date(2021, 1, 31)
    eps = _quarters(first, 24, 1.0)
    with session_scope(db_path) as s:
        _store(s, "PE", closes, eps=eps)
    with session_scope(db_path) as s:
        sd = load_stock_data(s, "PE")
    d = pd.Timestamp("2024-06-03")
    ind = indicators_at(sd, d)
    published = [(pe, v) for pe, v in eps if pd.Timestamp(pe) + pd.Timedelta(days=45) <= d]
    ttm = sum(v for _, v in published[-4:])
    assert ind["pe"] == pytest.approx(100.0 / ttm)


def _universe(s, n=6, seed=10):
    syms = []
    for i in range(n):
        sym = f"S{i}"
        _store(s, sym, _wave(1300, seed + i, drift=0.0002 + 0.0004 * (i % 3)))
        syms.append(sym)
    _store(s, "BENCH", _wave(1300, 99, drift=0.0003))
    return syms


def _params(syms, **kw):
    base = dict(profile="medium", symbols=syms, start=END - timedelta(days=900), end=END, rebalance="weekly",
                max_positions=3, capital=100_000, cost_bps=5, slippage_bps=5, benchmark="BENCH")
    base.update(kw)
    return Params(**base)


def _load(s, syms):
    return {x: load_stock_data(s, x) for x in syms}, load_stock_data(s, "BENCH")


def test_run_is_deterministic_and_consistent(db_path):
    with session_scope(db_path) as s:
        syms = _universe(s)
    with session_scope(db_path) as s:
        data, bench = _load(s, syms)
    p = _params(syms)
    r1, r2 = run(data, bench, p), run(data, bench, p)
    assert r1.metrics == r2.metrics and len(r1.trades) == len(r2.trades) > 0
    assert r1.equity.iloc[0] == pytest.approx(100_000, rel=0.01)
    assert r1.benchmark.iloc[0] == pytest.approx(100_000)
    assert all(t.entry_date > p.start for t in r1.trades)
    held_at_once = max(sum(1 for t in r1.trades if t.entry_date <= d and (t.exit_date is None or t.exit_date > d))
                       for d in r1.equity.index.date)
    assert held_at_once <= 3


def test_future_prices_do_not_change_past_decisions(db_path):
    """Crash every stock after a cut-off date: trades opened before it must be identical."""
    with session_scope(db_path) as s:
        syms = _universe(s)
    with session_scope(db_path) as s:
        data, bench = _load(s, syms)
    cutoff = np.datetime64(pd.Timestamp(END - timedelta(days=300)), "ns")
    crashed = {}
    for sym, sd in data.items():
        import copy

        c = copy.deepcopy(sd)
        after = c.dates > cutoff
        c.tr = np.where(after, c.tr * 0.5, c.tr)
        c.sc = np.where(after, c.sc * 0.5, c.sc)
        crashed[sym] = c
    p = _params(syms)
    a, b = run(data, bench, p), run(crashed, bench, p)
    before = lambda r: [(t.symbol, t.entry_date) for t in r.trades if np.datetime64(pd.Timestamp(t.entry_date), "ns") <= cutoff]  # noqa: E731
    assert before(a) == before(b) and before(a)


def test_metrics_and_rebalance_calendar():
    idx = pd.bdate_range("2024-01-01", periods=505)
    eq = pd.Series(np.linspace(100, 121, 505), index=idx)
    m = metrics(eq, [])
    assert m["total_return"] == pytest.approx(0.21)
    assert m["max_drawdown"] == pytest.approx(0.0)
    assert m["trades"] == 0
    assert len(rebalance_dates(idx, "monthly")) == len(pd.period_range(idx[0], idx[-1], freq="M"))
    assert all(d.weekday() == 4 for d in rebalance_dates(idx, "weekly")[:-1])


# ---------------------------------------------------------------- contrarian
def _contrarian_ind(**kw):
    ind = {"symbol": "X", "sector": "Industrials", "price": 60.0, "w52_high": 100.0, "w52_low": 55.0,
           "rsi14": 25.0, "sma200": 80.0, "dist_sma200": -0.25, "pe_pct": 0.1, "pe_hist_now": 9.0, "pe_p30": 12.0,
           "pe_p80": 20.0, "pe_hist_years": 8, "pe_median": 15.0, "eps_negative": False, "fcf": 1e8,
           "debtToEquity": 60.0, "returnOnEquity": 0.12, "pays_dividend": False, "atr14": 2.0, "smart": {},
           "peers": {}}
    ind.update(kw)
    return ind


def test_contrarian_buys_out_of_favour_quality_and_caps_value_traps():
    good = assess(_contrarian_ind(), "contrarian")
    assert good.verdict == "Accumulate" and not good.capped
    assert good.levels["target"] == pytest.approx(80.0)  # nearer of 200-day (80) and median P/E (100)
    assert good.levels["stop"] == pytest.approx(54.0)  # 3 x ATR below, within the 25% cap
    trap = assess(_contrarian_ind(eps_negative=True, fcf=-5e7, debtToEquity=350.0), "contrarian")
    assert trap.verdict == "Wait" and trap.score < THRESHOLD
    assert len(trap.capped) == 2 and "guardrails" in trap.level_notes[0]
    recovered = assess(_contrarian_ind(price=99.0, rsi14=75.0, dist_sma200=0.2, pe_pct=0.9), "contrarian")
    assert recovered.stance == -1  # take profit once it has recovered
    names = {s.name for s in rules(_contrarian_ind())}
    assert {"Fall from 52-week high", "Oversold", "Below long-term trend"} <= names
