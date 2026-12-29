"""Backtests of the signal profiles on stored history (v2 FR-46..FR-52).

The strategy is exactly the live one: indicators are rebuilt as of each rebalance date and
scored with the same rules() / assess() as the Signals page. No look-ahead (FR-47, NFR-11):

- Indicators are computed once on the full adjusted history and read at each date. Later
  splits and dividends scale a whole window by the same factor, so every ratio (returns,
  RSI, distance from averages, percentiles) equals what was knowable on that date.
- Earnings enter the P/E on their typical publication date (period end + reporting lag);
  quality ratios come from annual statements published by then, not today's snapshot.
- Smart money, industry peers, analyst forecasts and short interest have no stored history,
  so those rules are left out of backtests.

Orders from a signal on day D execute at the next trading day's close, with costs on both
sides. Positions are valued on the total-return series (dividends reinvested, gross).
"""
from __future__ import annotations

import logging
import math
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from typing import Callable

import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from analytics.adjust import adjust, split_adjusted_dividends
from analytics.data import load_dividends, load_fundamentals, load_prices, load_splits
from analytics.indicators import atr, rsi, sma
from analytics.signals import GUARDRAILS, PROFILES, THRESHOLD, assess, rules
from analytics.valuation import ANNUAL_LAG, dividend_yield_series, eps_fx, eps_series, pe_series

log = logging.getLogger(__name__)

DAY = np.timedelta64(1, "D")
QUALITY_METRICS = {"ni": ("Net Income", "Net Income Common Stockholders"), "rev": ("Total Revenue",),
                   "eq": ("Stockholders Equity", "Common Stock Equity"), "debt": ("Total Debt",),
                   "fcf": ("Free Cash Flow",)}
LIMITATIONS = [
    "Survivorship bias: the stocks are today's index members and watchlist, so companies that were dropped or "
    "went bust are missing. This flatters results.",
    "Smart money, industry peers, analyst forecasts and short interest have no stored history and are left out; "
    "the live Signals page uses them.",
    "Quality ratios come from the stored annual statements (usually the last 4 years), so earlier dates are "
    "scored on fewer rules.",
    "Dividends are reinvested gross (no withholding tax). Orders fill at the next trading day's close.",
    "Returns are in each stock's own currency (no FX) and depend on the price provider's data, gaps included.",
]


# ---------------------------------------------------------------- per-stock data
@dataclass
class StockData:
    symbol: str
    sector: str | None
    dates: np.ndarray  # datetime64[ns]
    sc: np.ndarray  # split-adjusted close
    tr: np.ndarray  # total-return close
    volume: np.ndarray
    sma50: np.ndarray
    sma200: np.ndarray
    rsi14: np.ndarray
    atr_rel: np.ndarray  # ATR as a share of the close
    logret: np.ndarray
    cross: np.ndarray  # 1 = 50-day above 200-day, 0 below, nan before both exist
    cross_since: np.ndarray  # date of the last change of `cross` (NaT if none)
    pe: np.ndarray  # P/E on each date with earnings published by then (nan if none/negative)
    dy: np.ndarray  # trailing dividend yield
    div_dates: np.ndarray
    divs_split: pd.Series  # split-adjusted dividends
    eps_dates: np.ndarray  # publication dates of trailing EPS
    eps_vals: np.ndarray
    statements: dict[str, tuple[np.ndarray, np.ndarray]] = field(default_factory=dict)  # metric -> (published, value)

    def index_at(self, d: np.datetime64) -> int:
        """Position of the last bar on or before d (-1 if none)."""
        return int(np.searchsorted(self.dates, d, side="right")) - 1


def _annual_published(fund: pd.DataFrame, names: tuple[str, ...]) -> tuple[np.ndarray, np.ndarray]:
    if fund.empty:
        return np.array([], dtype="datetime64[ns]"), np.array([])
    sub = fund[(fund["period_type"] == "annual")]
    for name in names:
        x = sub[sub["metric"] == name].dropna(subset=["value"]).sort_values("period_end")
        if not x.empty:
            pub = (pd.DatetimeIndex(x["period_end"]) + pd.Timedelta(days=ANNUAL_LAG)).to_numpy()
            return pub, x["value"].to_numpy(dtype=float)
    return np.array([], dtype="datetime64[ns]"), np.array([])


def load_stock_data(s: Session, symbol: str, sector: str | None = None) -> StockData | None:
    prices = load_prices(s, symbol)
    if len(prices) < 60:
        return None
    divs, splits, fund = load_dividends(s, symbol), load_splits(s, symbol), load_fundamentals(s, symbol)
    fx = eps_fx(s, symbol)
    adj = adjust(prices, divs, splits)
    sc, tr = adj["split_close"], adj["adj_close"]
    s50, s200 = sma(sc, 50), sma(sc, 200)
    cross = pd.Series(np.where(s50.isna() | s200.isna(), np.nan, (s50 > s200).astype(float)), index=sc.index)
    valid = cross.dropna()
    changed = valid.ne(valid.shift()) & valid.shift().notna()
    since = pd.Series(pd.NaT, index=sc.index, dtype="datetime64[ns]")
    since.loc[changed[changed].index] = changed[changed].index
    since = since.ffill()
    a = atr(adj["adj_high"].fillna(tr), adj["adj_low"].fillna(tr), tr) if "adj_high" in adj else pd.Series(np.nan, index=tr.index)
    eps = eps_series(fund, fx)
    data = StockData(
        symbol=symbol, sector=sector, dates=sc.index.to_numpy(dtype="datetime64[ns]"),
        sc=sc.to_numpy(dtype=float), tr=tr.to_numpy(dtype=float),
        volume=adj["volume"].to_numpy(dtype=float),
        sma50=s50.to_numpy(dtype=float), sma200=s200.to_numpy(dtype=float), rsi14=rsi(sc).to_numpy(dtype=float),
        atr_rel=(a / tr).to_numpy(dtype=float), logret=np.log(tr).diff().to_numpy(dtype=float),
        cross=cross.to_numpy(dtype=float), cross_since=since.to_numpy(dtype="datetime64[ns]"),
        pe=pe_series(adj, fund, fx).reindex(sc.index).to_numpy(dtype=float),
        dy=dividend_yield_series(adj, divs, splits).reindex(sc.index).to_numpy(dtype=float),
        div_dates=pd.DatetimeIndex(divs.index).to_numpy(dtype="datetime64[ns]"),
        divs_split=split_adjusted_dividends(divs, splits),
        eps_dates=pd.DatetimeIndex(eps.index).to_numpy(dtype="datetime64[ns]"), eps_vals=eps.to_numpy(dtype=float),
    )
    for key, names in QUALITY_METRICS.items():
        data.statements[key] = _annual_published(fund, names)
    return data


# ---------------------------------------------------------------- indicators as of a date
def _num(v) -> float | None:
    return None if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))) else float(v)


def _asof(dates: np.ndarray, values: np.ndarray, d: np.datetime64) -> float | None:
    i = int(np.searchsorted(dates, d, side="right")) - 1
    return _num(values[i]) if i >= 0 else None


def _ret(sd: StockData, i: int, days: int) -> float | None:
    j = int(np.searchsorted(sd.dates, sd.dates[i] - days * DAY, side="right")) - 1
    return float(sd.tr[i] / sd.tr[j] - 1) if j >= 0 and sd.tr[j] else None


def indicators_at(sd: StockData, d, guardrails: dict | None = None) -> dict | None:
    """The live indicator dict (signals.compute_indicators) rebuilt from data knowable on date d."""
    d = np.datetime64(pd.Timestamp(d), "ns")
    i = sd.index_at(d)
    if i < 29:
        return None
    price = float(sd.sc[i])
    now = sd.dates[i]
    ind: dict = {"symbol": sd.symbol, "sector": sd.sector, "currency": None, "price": price,
                 "price_date": str(pd.Timestamp(now).date()), "bars": i + 1, "forward_pe": None,
                 "smart": {}, "peers": {}, "short_pct": None, "guardrails": guardrails or GUARDRAILS}
    ind["sma50"], ind["sma200"] = _num(sd.sma50[i]), _num(sd.sma200[i])
    if ind["sma200"]:
        ind["dist_sma200"] = price / ind["sma200"] - 1
        if not math.isnan(sd.cross[i]):
            ind["golden"] = bool(sd.cross[i])
            since = sd.cross_since[i]
            ind["cross_days"] = None if np.isnat(since) else int((now - since) / DAY)
    ind["rsi14"] = _num(sd.rsi14[i])
    ind["atr14"] = _num(sd.atr_rel[i] * price)
    ind["ret_1m"], ind["ret_3m"], ind["ret_12m"] = _ret(sd, i, 30), _ret(sd, i, 91), _ret(sd, i, 365)
    j1 = int(np.searchsorted(sd.dates, now - 30 * DAY, side="right")) - 1
    j12 = int(np.searchsorted(sd.dates, now - 365 * DAY, side="right")) - 1
    ind["mom_12_1"] = float(sd.tr[j1] / sd.tr[j12] - 1) if j1 >= 0 and j12 >= 0 else None
    lr = sd.logret[max(1, i - 19):i + 1]
    ind["vol20"] = float(np.std(lr, ddof=1) * np.sqrt(252)) if i >= 20 and len(lr) == 20 else None
    w0 = int(np.searchsorted(sd.dates, now - 365 * DAY, side="right"))
    trw, scw = sd.tr[w0:i + 1], sd.sc[w0:i + 1]
    ind["maxdd_1y"] = float((trw / np.maximum.accumulate(trw) - 1).min())
    lo, hi = float(scw.min()), float(scw.max())
    ind["w52_low"], ind["w52_high"], ind["w52_pos"] = lo, hi, ((price - lo) / (hi - lo) if hi > lo else None)
    vol = sd.volume[:i + 1]
    vol = vol[~np.isnan(vol)]
    ind["volume_ratio"] = (float(vol[-5:].mean() / vol[-50:].mean())
                           if len(vol) >= 50 and vol[-50:].mean() else None)

    # valuation vs own history (earnings published by d)
    pe = sd.pe[:i + 1]
    pe = pe[~np.isnan(pe)]
    ind["pe"] = _num(sd.pe[i])
    if len(pe) >= 250:
        last = float(pe[-1])
        ind["pe_median"] = float(np.median(pe))
        ind["pe_hist_years"] = round(len(pe) / 252, 1)
        ind["pe_pct"] = float((pe < last).mean())
        ind["pe_p30"], ind["pe_p80"] = float(np.quantile(pe, 0.3)), float(np.quantile(pe, 0.8))
        ind["pe_hist_now"] = last
    eps_now = _asof(sd.eps_dates, sd.eps_vals, now)
    ind["eps_negative"] = eps_now is not None and eps_now <= 0

    # income
    ind["yield"] = _num(sd.dy[i])
    past_divs = sd.div_dates[sd.div_dates <= now]
    ind["pays_dividend"] = bool(len(past_divs) and past_divs[-1] >= now - 400 * DAY)
    if ind["pays_dividend"] and ind["yield"] is not None:
        dy = sd.dy[:i + 1]
        keep = (sd.dates[:i + 1] >= past_divs[0] + 365 * DAY) & (dy > 0)
        valid = dy[keep]
        if len(valid) >= 250:
            ind["yield_hist_years"] = round(len(valid) / 252, 1)
            ind["yield_pct"] = float((valid < ind["yield"]).mean())
            ind["yield_p20"], ind["yield_p70"] = float(np.quantile(valid, 0.2)), float(np.quantile(valid, 0.7))
        ind["ttm_div"] = ind["yield"] * price
        ds = sd.divs_split[sd.divs_split.index <= pd.Timestamp(now)]
        yearly = ds.groupby(ds.index.year).sum()
        full = yearly[yearly.index < pd.Timestamp(now).year]
        if len(full) >= 2:
            ind["div_cut"] = bool(full.iloc[-1] < 0.9 * full.iloc[-2])
        if len(full) >= 6 and full.iloc[-6] > 0:
            ind["div_cagr5"] = float((full.iloc[-1] / full.iloc[-6]) ** (1 / 5) - 1)

    # quality from annual statements published by d
    st = {k: _asof(pub, val, now) if len(pub) else None for k, (pub, val) in sd.statements.items()}
    ni, rev, eq, debt = st.get("ni"), st.get("rev"), st.get("eq"), st.get("debt")
    ind["returnOnEquity"] = ni / eq if ni is not None and eq and eq > 0 else None
    ind["profitMargins"] = ni / rev if ni is not None and rev else None
    ind["debtToEquity"] = debt / eq * 100 if debt is not None and eq and eq > 0 else None
    ind["payoutRatio"] = (ind.get("ttm_div") / eps_now if ind.get("ttm_div") and eps_now and eps_now > 0
                          else None)
    ind["fcf"] = st.get("fcf")
    return ind


# ---------------------------------------------------------------- engine
@dataclass
class Params:
    profile: str
    symbols: list[str]
    start: date
    end: date
    rebalance: str = "monthly"  # daily | weekly | monthly
    max_positions: int = 10
    capital: float = 100_000.0
    cost_bps: float = 10.0  # commission per side
    slippage_bps: float = 5.0  # per side
    use_levels: bool = True  # exit on the profile's suggested stop / target
    max_hold_days: int = 0  # time stop (0 = none)
    min_coverage: float = 0.5
    benchmark: str | None = None
    guardrails: dict = field(default_factory=lambda: dict(GUARDRAILS))

    def as_dict(self) -> dict:
        d = asdict(self)
        d["start"], d["end"] = self.start.isoformat(), self.end.isoformat()
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Params":
        d = dict(d)
        d["start"], d["end"] = date.fromisoformat(d["start"]), date.fromisoformat(d["end"])
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class Trade:
    symbol: str
    entry_date: date
    entry_price: float  # split-adjusted close, for charts
    entry_value: float  # cash paid including costs
    score: float
    units: float = 0.0  # total-return units held
    stop: float | None = None  # split-adjusted levels from the profile at entry
    target: float | None = None
    exit_date: date | None = None
    exit_price: float | None = None
    exit_value: float | None = None
    exit_reason: str | None = None

    @property
    def ret(self) -> float | None:
        return self.exit_value / self.entry_value - 1 if self.exit_value is not None and self.entry_value else None


@dataclass
class Result:
    equity: pd.Series
    benchmark: pd.Series | None
    trades: list[Trade]
    metrics: dict
    benchmark_metrics: dict | None
    evaluated: int


def rebalance_dates(calendar: pd.DatetimeIndex, how: str) -> pd.DatetimeIndex:
    if how == "daily" or calendar.empty:
        return calendar
    s = pd.Series(calendar, index=calendar)
    key = s.dt.to_period("W" if how == "weekly" else "M")
    return pd.DatetimeIndex(s.groupby(key).max().to_numpy())


def _calendar(data: dict[str, StockData], bench: StockData | None, start: date, end: date) -> pd.DatetimeIndex:
    if bench is not None:
        idx = pd.DatetimeIndex(bench.dates)
    else:
        idx = pd.DatetimeIndex(np.unique(np.concatenate([sd.dates for sd in data.values()]))) if data else pd.DatetimeIndex([])
    return idx[(idx >= pd.Timestamp(start)) & (idx <= pd.Timestamp(end))]


def _on_calendar(values: np.ndarray, dates: np.ndarray, cal: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Values carried forward onto the calendar, and whether the stock had a fresh bar (within 5 days)."""
    pos = np.searchsorted(dates, cal, side="right") - 1
    ok = pos >= 0
    out = np.full(len(cal), np.nan)
    out[ok] = values[pos[ok]]
    fresh = ok & ((cal - dates[np.maximum(pos, 0)]) <= 5 * DAY)
    return out, fresh


def run(data: dict[str, StockData], bench: StockData | None, p: Params,
        progress: Callable[[str, float], None] = lambda m, f: None,
        should_cancel: Callable[[], bool] = lambda: False) -> Result:
    cal = _calendar(data, bench, p.start, p.end)
    if len(cal) < 2:
        raise ValueError("No trading days with data in the chosen period.")
    caln = cal.to_numpy(dtype="datetime64[ns]")
    rebal = set(rebalance_dates(cal, p.rebalance))
    syms = sorted(data)
    tr_cal, sc_cal, fresh = {}, {}, {}
    for sym in syms:
        tr_cal[sym], fresh[sym] = _on_calendar(data[sym].tr, data[sym].dates, caln)
        sc_cal[sym], _ = _on_calendar(data[sym].sc, data[sym].dates, caln)
    side_cost = (p.cost_bps + p.slippage_bps) / 10_000
    cash = float(p.capital)
    held: dict[str, Trade] = {}
    trades: list[Trade] = []
    pending_sells: dict[str, str] = {}
    pending_buys: list[tuple[str, float, float | None, float | None]] = []
    equity = np.zeros(len(cal))
    evaluated = 0
    n_rebal = max(len(rebal), 1)
    done_rebal = 0

    def value(k: int) -> float:
        return cash + sum(t.units * tr_cal[s][k] for s, t in held.items() if not math.isnan(tr_cal[s][k]))

    for k, day in enumerate(cal):
        # 1. execute yesterday's orders at today's close: sells first, then buys
        for sym, reason in sorted(pending_sells.items()):
            t = held.get(sym)
            px = tr_cal[sym][k]
            if t is None or math.isnan(px):
                continue
            proceeds = t.units * px * (1 - side_cost)
            cash += proceeds
            t.exit_date, t.exit_price, t.exit_value, t.exit_reason = day.date(), float(sc_cal[sym][k]), proceeds, reason
            del held[sym]
        pending_sells.clear()
        if pending_buys:
            slot = value(k) / p.max_positions
            for sym, score, stop, target in pending_buys:
                px = tr_cal[sym][k]
                if sym in held or math.isnan(px) or not fresh[sym][k] or len(held) >= p.max_positions:
                    continue
                amount = min(cash, slot)
                if amount < slot * 0.2:
                    continue
                cash -= amount
                t = Trade(sym, day.date(), float(sc_cal[sym][k]), amount, score, units=amount * (1 - side_cost) / px,
                          stop=stop, target=target)
                held[sym] = t
                trades.append(t)
            pending_buys = []
        equity[k] = value(k)

        # 2. exits checked on each close (executed next day)
        for sym, t in held.items():
            sc = sc_cal[sym][k]
            if math.isnan(sc):
                continue
            if p.use_levels and t.stop and sc <= t.stop:
                pending_sells[sym] = "stop"
            elif p.use_levels and t.target and sc >= t.target:
                pending_sells[sym] = "target"
            elif p.max_hold_days and (day.date() - t.entry_date).days >= p.max_hold_days:
                pending_sells[sym] = "time"

        # 3. rebalance on signal dates
        if day not in rebal or k == len(cal) - 1:
            continue
        if should_cancel():
            from ingestion.service import Cancelled

            raise Cancelled()
        done_rebal += 1
        progress(f"Rebalance {done_rebal}/{n_rebal}: {day.date()}", done_rebal / n_rebal)
        scored: list[tuple[float, str, object]] = []
        for sym in syms:
            if not fresh[sym][k]:
                continue
            ind = indicators_at(data[sym], day, p.guardrails)
            if ind is None:
                continue
            a = assess(ind, p.profile, rules(ind))
            evaluated += 1
            if sym in held:
                if a.stance < 0 and sym not in pending_sells:
                    pending_sells[sym] = "signal"
            elif a.stance > 0 and a.coverage >= p.min_coverage:
                scored.append((a.score, sym, a))
        free = p.max_positions - (len(held) - len(pending_sells))
        for score, sym, a in sorted(scored, key=lambda x: (-x[0], x[1]))[:max(free, 0)]:
            lv = a.levels
            pending_buys.append((sym, score, lv.get("stop"), lv.get("target")))

    eq = pd.Series(equity, index=cal)
    bench_eq = None
    if bench is not None:
        b, _ = _on_calendar(bench.tr, bench.dates, caln)
        b = pd.Series(b, index=cal).ffill().bfill()
        bench_eq = b / b.iloc[0] * p.capital
    for sym, t in held.items():  # still open: marked at the last close
        t.exit_value = t.units * tr_cal[sym][-1] if not math.isnan(tr_cal[sym][-1]) else None
        t.exit_price = float(sc_cal[sym][-1]) if not math.isnan(sc_cal[sym][-1]) else None
        t.exit_reason = "open"
    return Result(eq, bench_eq, trades, metrics(eq, trades), metrics(bench_eq) if bench_eq is not None else None,
                  evaluated)


def metrics(eq: pd.Series, trades: list[Trade] | None = None) -> dict:
    """Performance figures for an equity curve; trade statistics when `trades` is given."""
    eq = eq.dropna()
    if len(eq) < 2 or eq.iloc[0] <= 0:
        return {}
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1 / 365.25)
    total = float(eq.iloc[-1] / eq.iloc[0] - 1)
    r = eq.pct_change().dropna()
    vol = float(r.std() * np.sqrt(252)) if len(r) > 1 else None
    out = {"total_return": total, "cagr": float((1 + total) ** (1 / years) - 1) if total > -1 else -1.0,
           "max_drawdown": float((eq / eq.cummax() - 1).min()), "volatility": vol,
           "sharpe": float(r.mean() / r.std() * np.sqrt(252)) if len(r) > 1 and r.std() else None,
           "years": round(years, 2), "final_value": float(eq.iloc[-1])}
    if trades:
        closed = [t for t in trades if t.exit_reason != "open" and t.ret is not None]
        rets = [t.ret for t in closed]
        out.update(trades=len(trades), closed_trades=len(closed), open_positions=len(trades) - len(closed),
                   win_rate=float(np.mean([x > 0 for x in rets])) if rets else None,
                   avg_trade_return=float(np.mean(rets)) if rets else None,
                   avg_holding_days=float(np.mean([(t.exit_date - t.entry_date).days for t in closed])) if closed else None,
                   turnover=float((sum(t.entry_value for t in trades) + sum(t.exit_value or 0 for t in closed))
                                  / eq.mean() / years / 2))
        reasons: dict[str, int] = {}
        for t in closed:
            reasons[t.exit_reason] = reasons.get(t.exit_reason, 0) + 1
        out["exit_reasons"] = reasons
    elif trades is not None:
        out["trades"] = 0
    return out


# ---------------------------------------------------------------- saved runs (background job)
def load_universe(s: Session, symbols: list[str], progress=lambda m, f: None,
                  should_cancel: Callable[[], bool] = lambda: False) -> dict[str, StockData]:
    from db.models import Ticker

    out = {}
    for n, sym in enumerate(symbols):
        if should_cancel():
            from ingestion.service import Cancelled

            raise Cancelled()
        if n % 25 == 0:
            progress(f"Loading {n}/{len(symbols)}: {sym}", n / max(len(symbols), 1))
        t = s.get(Ticker, sym)
        try:
            sd = load_stock_data(s, sym, t.sector if t else None)
        except Exception:  # noqa: BLE001 - skip a stock with unusable data
            log.exception("backtest load failed", extra={"symbol": sym})
            continue
        if sd is not None:
            out[sym] = sd
    return out


def execute_saved(db_path, run_id: int, progress=lambda m, f: None,
                  should_cancel: Callable[[], bool] = lambda: False) -> str:
    """Run a saved BacktestRun and store its results. Returns a summary line."""
    from db.models import BacktestRun, BacktestTrade, utcnow
    from db.session import session_scope

    with session_scope(db_path) as s:
        run_row = s.get(BacktestRun, run_id)
        p = Params.from_dict(run_row.params)
        run_row.status, run_row.started_at = "running", utcnow()
    try:
        with session_scope(db_path) as s:  # reads only: progress writes never wait on this session
            data = load_universe(s, p.symbols, lambda m, f: progress(m, f * 0.25), should_cancel)
            bench = load_stock_data(s, p.benchmark) if p.benchmark else None
        if not data:
            raise ValueError("None of the chosen stocks has enough price history.")
        res = run(data, bench, p, lambda m, f: progress(m, 0.25 + f * 0.75), should_cancel)
    except Exception as exc:
        from ingestion.service import Cancelled

        with session_scope(db_path) as s:
            row = s.get(BacktestRun, run_id)
            row.status = "cancelled" if isinstance(exc, Cancelled) else "failed"
            row.message, row.finished_at = str(exc) or exc.__class__.__name__, utcnow()
        raise
    with session_scope(db_path) as s:
        row = s.get(BacktestRun, run_id)
        row.status, row.finished_at = "done", utcnow()
        row.metrics, row.benchmark_metrics = res.metrics, res.benchmark_metrics
        row.equity = {"dates": [d.date().isoformat() for d in res.equity.index],
                      "equity": [round(float(v), 2) for v in res.equity],
                      "benchmark": [round(float(v), 2) for v in res.benchmark] if res.benchmark is not None else None}
        row.limitations = LIMITATIONS
        row.message = (f"{len(data)} of {len(p.symbols)} stocks with data, {res.evaluated} evaluations, "
                       f"{len(res.trades)} trades")
        for t in res.trades:
            s.add(BacktestTrade(run_id=run_id, symbol=t.symbol, entry_date=t.entry_date, entry_price=t.entry_price,
                                exit_date=t.exit_date, exit_price=t.exit_price, ret=t.ret, exit_reason=t.exit_reason,
                                score=t.score))
    m = res.metrics
    return (f"total {m.get('total_return', 0) * 100:+.1f}%, CAGR {m.get('cagr', 0) * 100:+.1f}%, "
            f"max drawdown {m.get('max_drawdown', 0) * 100:.1f}%, {m.get('trades', 0)} trades")


def default_benchmark(symbols: list[str]) -> str:
    from ingestion.universe import MARKET_BENCHMARKS
    from providers.markets import market_for_symbol

    markets = pd.Series([market_for_symbol(x) for x in symbols]).value_counts()
    return MARKET_BENCHMARKS.get(markets.index[0] if len(markets) else "US", "SPY")


def profile_defaults(profile: str) -> dict:
    """Sensible starting parameters per profile."""
    return {"dividend": {"rebalance": "monthly", "use_levels": False, "max_hold_days": 0},
            "long_term": {"rebalance": "monthly", "use_levels": False, "max_hold_days": 0},
            "medium": {"rebalance": "weekly", "use_levels": True, "max_hold_days": 180},
            "short": {"rebalance": "weekly", "use_levels": True, "max_hold_days": 30},
            "contrarian": {"rebalance": "monthly", "use_levels": True, "max_hold_days": 365}}.get(profile, {})


__all__ = ["Params", "Result", "StockData", "Trade", "LIMITATIONS", "indicators_at", "load_stock_data", "run",
           "metrics", "execute_saved", "rebalance_dates", "default_benchmark", "profile_defaults", "THRESHOLD",
           "PROFILES"]
