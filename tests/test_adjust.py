import pandas as pd
import pytest

from analytics.adjust import adjust, split_adjusted_dividends
from analytics.indicators import week52
from providers.yfinance_provider import _split_factor_after


def _prices(values, start="2024-01-01"):
    idx = pd.bdate_range(start, periods=len(values))
    return pd.DataFrame({"open": values, "high": values, "low": values, "close": values,
                         "volume": [1000.0] * len(values)}, index=idx)


def test_split_adjustment_makes_series_continuous():
    # 2-for-1 split on day 3: raw price halves
    p = _prices([100.0, 102.0, 51.0, 52.0])
    splits = pd.Series({p.index[2]: 2.0})
    out = adjust(p, None, splits)
    assert list(out["split_close"]) == pytest.approx([50.0, 51.0, 51.0, 52.0])
    assert list(out["close"]) == [100.0, 102.0, 51.0, 52.0]  # raw untouched


def test_dividend_adjustment_scales_earlier_prices():
    p = _prices([100.0, 100.0, 98.0, 98.0])
    divs = pd.Series({p.index[2]: 2.0})  # ex-date day 3, prev close 100 -> factor 0.98
    out = adjust(p, divs, None)
    assert out["adj_close"].iloc[0] == pytest.approx(98.0)
    assert out["adj_close"].iloc[2] == pytest.approx(98.0)
    assert out["adj_close"].pct_change().iloc[2] == pytest.approx(0.0)


def test_split_and_dividend_combined():
    p = _prices([200.0, 100.0, 99.0])
    splits = pd.Series({p.index[1]: 2.0})
    divs = pd.Series({p.index[2]: 1.0})  # factor 1 - 1/100 = 0.99
    out = adjust(p, divs, splits)
    assert out["adj_close"].iloc[0] == pytest.approx(200 / 2 * 0.99)
    assert out["adj_close"].iloc[1] == pytest.approx(100 * 0.99)
    assert out["adj_close"].iloc[2] == pytest.approx(99.0)


def test_split_adjusted_dividends():
    divs = pd.Series({pd.Timestamp("2024-01-01"): 2.0, pd.Timestamp("2024-03-01"): 1.0})
    splits = pd.Series({pd.Timestamp("2024-02-01"): 2.0})
    assert list(split_adjusted_dividends(divs, splits)) == pytest.approx([1.0, 1.0])


def test_yfinance_unadjust_factor():
    idx = pd.DatetimeIndex(pd.to_datetime(["2024-06-07", "2024-06-10", "2024-06-11"]))
    f = _split_factor_after(idx, pd.Series({pd.Timestamp("2024-06-10"): 10.0}))
    assert list(f) == [10.0, 1.0, 1.0]


def test_week52_position():
    s = pd.Series([10.0, 20.0, 15.0], index=pd.bdate_range("2024-01-01", periods=3))
    lo, hi, pos = week52(s)
    assert (lo, hi, pos) == (10.0, 20.0, 0.5)


def test_adjust_empty():
    out = adjust(pd.DataFrame(columns=["open", "high", "low", "close", "volume"]))
    assert "adj_close" in out and out.empty
