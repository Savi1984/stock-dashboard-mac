"""Forecasts as probability ranges, judged against what happened (v2 FR-85..FR-90).

- Stock outlook (FR-85): base rates from history. On every month-end in the stored history, each
  stock is scored with the live rules as of that date (analytics.backtest.indicators_at, no
  look-ahead) and the US economy phase is rebuilt from FRED data published by then. Forward
  1/3/6/12-month total returns are collected per (profile, score band, economy phase). A stock's
  outlook today is the distribution for its current band and phase: chance of a gain and the
  10th/50th/90th percentile return. Samples overlap and the stocks are today's index members, so
  the ranges are indicative, never precise.
- Sector outlook (FR-86): sector phases are rebuilt monthly from history with the same rules, and
  the odds of each phase three months later are counted from past phase changes.
- Every forecast shown is logged and, once due, compared with the outcome (FR-88).
"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Callable

import numpy as np
import pandas as pd
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from analytics.industries import (
    CONSUMER_SECTORS,
    _growth_at,
    consumer_health_from,
    economy_phase_from,
    load_all_macro,
    sector_phase,
)
from analytics.signals import PROFILES, assess, rules
from db.models import ForecastBase, ForecastLog, SectorPhaseHistory, Ticker

log = logging.getLogger(__name__)

HORIZONS = {"1m": 21, "3m": 63, "6m": 126, "12m": 252}  # trading days
HORIZON_DAYS = {"1m": 30, "3m": 91, "6m": 182, "12m": 365}
BANDS = [(-9, -0.8, "≤ -0.8"), (-0.8, -0.4, "-0.8 to -0.4"), (-0.4, 0.0, "-0.4 to 0"), (0.0, 0.4, "0 to 0.4"),
         (0.4, 0.8, "0.4 to 0.8"), (0.8, 9, "≥ 0.8")]
MIN_SAMPLES = 30


def band_of(score: float) -> str:
    for lo, hi, label in BANDS:
        if lo <= score < hi:
            return label
    return BANDS[-1][2]


def month_ends(start: pd.Timestamp, end: pd.Timestamp) -> list[pd.Timestamp]:
    return list(pd.date_range(start, end, freq="BME"))


# ---------------------------------------------------------------- base rates
def build_base_rates(data: dict, macro: dict, start: pd.Timestamp, end: pd.Timestamp,
                     progress: Callable[[str, float], None] = lambda m, f: None,
                     should_cancel: Callable[[], bool] = lambda: False) -> pd.DataFrame:
    """Forward returns by (profile, band, economy phase, horizon) from point-in-time scores."""
    from analytics.backtest import indicators_at

    dates = month_ends(start, end)
    recs: list[tuple] = []
    for n, d in enumerate(dates):
        if should_cancel():
            from ingestion.service import Cancelled

            raise Cancelled()
        progress(f"Scoring history {n + 1}/{len(dates)}: {d.date()}", n / max(len(dates), 1))
        econ = economy_phase_from(macro, d)["phase"] or "unknown"
        dn = np.datetime64(d, "ns")
        for sym, sd in data.items():
            i = sd.index_at(dn)
            if i < 260 or (dn - sd.dates[i]) > np.timedelta64(5, "D"):
                continue
            ind = indicators_at(sd, d)
            if ind is None:
                continue
            sigs = rules(ind)
            fwd = {h: float(sd.tr[i + k] / sd.tr[i] - 1) for h, k in HORIZONS.items() if i + k < len(sd.tr)}
            if not fwd:
                continue
            for key in PROFILES:
                a = assess(ind, key, sigs)
                if a.coverage < 0.5:
                    continue
                b = band_of(a.score)
                for h, r in fwd.items():
                    recs.append((key, b, econ, h, r, sym))
    df = pd.DataFrame(recs, columns=["profile", "band", "econ", "horizon", "ret", "symbol"])
    return df


def summarise(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame()
    out = []
    for econ_key, frame in (("by_econ", df), ("any", df.assign(econ="any"))):
        for (p, b, e, h), g in frame.groupby(["profile", "band", "econ", "horizon"]):
            r = g["ret"].to_numpy()
            out.append({"profile": p, "band": b, "econ": e, "horizon": h, "n": len(r), "stocks": g["symbol"].nunique(),
                        "p_up": float((r > 0).mean()), "p10": float(np.quantile(r, 0.1)),
                        "p50": float(np.quantile(r, 0.5)), "p90": float(np.quantile(r, 0.9)), "mean": float(r.mean())})
    return pd.DataFrame(out)


def store_base_rates(s: Session, summary: pd.DataFrame, on: date) -> int:
    s.execute(delete(ForecastBase))
    for r in summary.itertuples(index=False):
        s.add(ForecastBase(computed_on=on, **r._asdict()))
    return len(summary)


def base_rates_age(s: Session) -> date | None:
    return s.scalar(select(func.max(ForecastBase.computed_on)))


def stock_outlook(s: Session, score: float, profile: str, econ: str | None) -> dict[str, dict]:
    """Per horizon: the base-rate distribution for this band and economy phase (or any phase when that
    sample is small); `None` values with a reason when there is not enough history (FR-89)."""
    band = band_of(score)
    rows = {(r.econ, r.horizon): r for r in s.scalars(select(ForecastBase).where(
        ForecastBase.profile == profile, ForecastBase.band == band))}
    out = {}
    for h in HORIZONS:
        r = rows.get((econ or "", h))
        basis = f"score {band} and a {econ.lower()}-cycle economy" if r is not None else None
        if r is None or r.n < MIN_SAMPLES:
            r, basis = rows.get(("any", h)), f"score {band} (any economy)"
        if r is None or r.n < MIN_SAMPLES:
            out[h] = {"enough": False, "n": r.n if r is not None else 0, "band": band}
            continue
        out[h] = {"enough": True, "n": r.n, "stocks": r.stocks, "p_up": r.p_up, "p10": r.p10, "p50": r.p50,
                  "p90": r.p90, "mean": r.mean, "basis": basis, "band": band}
    return out


# ---------------------------------------------------------------- sector phase history
def sector_history(s: Session, data: dict, macro: dict, bench, start: pd.Timestamp, end: pd.Timestamp,
                   market: str = "US") -> pd.DataFrame:
    """Monthly sector phases rebuilt from history with the live rules."""
    sectors: dict[str, list[str]] = defaultdict(list)
    for sym, sector, mkt in s.execute(select(Ticker.symbol, Ticker.sector, Ticker.market)):
        if mkt == market and sector and sector != "Benchmark" and sym in data:
            sectors[sector].append(sym)
    eps = {sym: pd.Series(sd.eps_vals, index=pd.DatetimeIndex(sd.eps_dates)) for sym, sd in data.items()
           if len(sd.eps_vals)}

    def ret(sd, d, days):
        dn = np.datetime64(d, "ns")
        i = sd.index_at(dn)
        j = sd.index_at(dn - np.timedelta64(days, "D"))
        return float(sd.tr[i] / sd.tr[j] - 1) if i >= 0 and j >= 0 and (dn - sd.dates[i]) <= np.timedelta64(5, "D") else None

    rows = []
    for d in month_ends(start, end):
        econ = economy_phase_from(macro, d)
        cons = consumer_health_from(macro, d)
        b3, b12 = (ret(bench, d, 91), ret(bench, d, 365)) if bench is not None else (None, None)
        for sector, syms in sectors.items():
            r3 = [x for x in (ret(data[x], d, 91) for x in syms) if x is not None]
            r12 = [x for x in (ret(data[x], d, 365) for x in syms) if x is not None]
            if len(r3) < 3:
                continue
            g = [x for x in (_growth_at(eps[x], d) for x in syms if x in eps) if x is not None]
            gp = [x for x in (_growth_at(eps[x], d - pd.Timedelta(days=60)) for x in syms if x in eps) if x is not None]
            row = {"excess_3m": np.mean(r3) - b3 if b3 is not None else None,
                   "excess_12m": np.mean(r12) - b12 if b12 is not None and r12 else None,
                   "eps_growth": float(np.median(g)) if len(g) >= 3 else None,
                   "eps_growth_prev": float(np.median(gp)) if len(gp) >= 3 else None}
            phase, _ = sector_phase(row, econ, cons if sector in CONSUMER_SECTORS else None)
            rows.append({"market": market, "sector": sector, "month": d.date(), "phase": phase})
    return pd.DataFrame(rows)


def store_sector_history(s: Session, hist: pd.DataFrame) -> int:
    s.execute(delete(SectorPhaseHistory))
    for r in hist.itertuples(index=False):
        s.add(SectorPhaseHistory(**r._asdict()))
    return len(hist)


def phase_odds(s: Session, market: str = "US", months_ahead: int = 3) -> tuple[dict, dict]:
    """(pooled, per sector): {current phase: Counter of the phase `months_ahead` later}."""
    rows = s.execute(select(SectorPhaseHistory.sector, SectorPhaseHistory.month, SectorPhaseHistory.phase)
                     .where(SectorPhaseHistory.market == market).order_by(SectorPhaseHistory.month)).all()
    pooled: dict[str, Counter] = defaultdict(Counter)
    per: dict[tuple[str, str], Counter] = defaultdict(Counter)
    by_sector: dict[str, list] = defaultdict(list)
    for sector, m, ph in rows:
        by_sector[sector].append(ph)
    for sector, seq in by_sector.items():
        for a, b in zip(seq, seq[months_ahead:]):
            if a and b:
                pooled[a][b] += 1
                per[(sector, a)][b] += 1
    return dict(pooled), dict(per)


def sector_outlook(current: str | None, sector: str, pooled: dict, per: dict) -> dict | None:
    if not current or current not in pooled:
        return None
    c = per.get((sector, current)) or Counter()
    use, basis = (c, f"{sector}'s own history") if sum(c.values()) >= 12 else (pooled[current], "all sectors' history")
    total = sum(use.values())
    probs = {k: v / total for k, v in use.most_common()}
    best = max(probs, key=probs.get)
    return {"probs": probs, "n": total, "basis": basis, "most_likely": best, "p": probs[best]}


# ---------------------------------------------------------------- log and track record (FR-88)
def log_stock_forecast(s: Session, symbol: str, profile: str, score: float, econ: str | None, outlook: dict,
                       price: float | None, today: date | None = None) -> int:
    """Store this week's forecast for a stock (once per symbol, profile and horizon per week)."""
    today = today or date.today()
    added = 0
    for h, o in outlook.items():
        if not o.get("enough"):
            continue
        recent = s.scalar(select(ForecastLog.id).where(
            ForecastLog.kind == "stock", ForecastLog.subject == symbol, ForecastLog.profile == profile,
            ForecastLog.horizon == h, ForecastLog.made_on > today - timedelta(days=6)).limit(1))
        if recent:
            continue
        s.add(ForecastLog(made_on=today, kind="stock", subject=symbol, profile=profile, horizon=h,
                          due_on=today + timedelta(days=HORIZON_DAYS[h]),
                          inputs={"score": score, "band": o["band"], "econ": econ, "basis": o["basis"], "n": o["n"],
                                  "price": price},
                          p_up=o["p_up"], p10=o["p10"], p50=o["p50"], p90=o["p90"]))
        added += 1
    return added


def log_sector_forecast(s: Session, market: str, sector: str, current: str, outlook: dict,
                        today: date | None = None) -> int:
    today = today or date.today()
    subject = f"{market}|{sector}"
    if s.scalar(select(ForecastLog.id).where(ForecastLog.kind == "sector", ForecastLog.subject == subject,
                                             ForecastLog.made_on > today - timedelta(days=6)).limit(1)):
        return 0
    s.add(ForecastLog(made_on=today, kind="sector", subject=subject, horizon="3m",
                      due_on=today + timedelta(days=HORIZON_DAYS["3m"]),
                      inputs={"current": current, "basis": outlook["basis"], "n": outlook["n"],
                              "probs": outlook["probs"]},
                      predicted=outlook["most_likely"], probability=outlook["p"]))
    return 1


def _total_return(s: Session, symbol: str, start: date, end: date) -> float | None:
    from analytics.adjust import adjust
    from analytics.data import load_dividends, load_prices, load_splits

    prices = load_prices(s, symbol, start - timedelta(days=10))
    if prices.empty:
        return None
    tr = adjust(prices, load_dividends(s, symbol), load_splits(s, symbol))["adj_close"]
    a, b = tr[tr.index <= pd.Timestamp(start)], tr[tr.index <= pd.Timestamp(end)]
    if a.empty or b.empty or b.index[-1] < pd.Timestamp(end) - pd.Timedelta(days=7):
        return None  # no price near the due date yet
    return float(b.iloc[-1] / a.iloc[-1] - 1)


def resolve_due(s: Session, today: date | None = None) -> int:
    """Compare forecasts that are due with what happened."""
    from db.models import IndustrySnapshot

    today = today or date.today()
    done = 0
    for f in s.scalars(select(ForecastLog).where(ForecastLog.resolved_on.is_(None), ForecastLog.due_on <= today)):
        if f.kind == "stock":
            r = _total_return(s, f.subject, f.made_on, f.due_on)
            if r is None:
                continue
            f.outcome = r
            f.hit_range = f.p10 <= r <= f.p90
            f.hit_direction = (f.p_up >= 0.5) == (r > 0)
        else:
            market, sector = f.subject.split("|", 1)
            snap = s.scalar(select(IndustrySnapshot.phase).where(
                IndustrySnapshot.market == market, IndustrySnapshot.level == "sector", IndustrySnapshot.name == sector,
                IndustrySnapshot.snap_date >= f.due_on).order_by(IndustrySnapshot.snap_date).limit(1))
            if snap is None:
                continue
            f.actual = snap
            f.hit_direction = snap == f.predicted
        f.resolved_on = today
        done += 1
    return done


def track_record(s: Session) -> dict:
    rows = s.execute(select(ForecastLog.kind, ForecastLog.horizon, ForecastLog.p_up, ForecastLog.outcome,
                            ForecastLog.hit_range, ForecastLog.hit_direction, ForecastLog.probability)
                     .where(ForecastLog.resolved_on.is_not(None))).all()
    df = pd.DataFrame(rows, columns=["kind", "horizon", "p_up", "outcome", "hit_range", "hit_direction", "prob"])
    pending = s.scalar(select(func.count()).select_from(ForecastLog).where(ForecastLog.resolved_on.is_(None))) or 0
    out = {"pending": int(pending), "resolved": len(df), "stock": None, "sector": None, "calibration": None}
    st = df[df["kind"] == "stock"]
    if len(st):
        out["stock"] = st.groupby("horizon").agg(n=("outcome", "size"), direction=("hit_direction", "mean"),
                                                 in_range=("hit_range", "mean"), avg_return=("outcome", "mean")).reset_index()
        bins = pd.cut(st["p_up"], [0, 0.4, 0.5, 0.6, 0.7, 1.0], include_lowest=True)
        out["calibration"] = (st.assign(up=st["outcome"] > 0, bin=bins.astype(str))
                              .groupby("bin").agg(n=("up", "size"), predicted=("p_up", "mean"), actual=("up", "mean"))
                              .reset_index())
    se = df[df["kind"] == "sector"]
    if len(se):
        out["sector"] = {"n": len(se), "hit_rate": float(se["hit_direction"].mean()), "avg_prob": float(se["prob"].mean())}
    return out


# ---------------------------------------------------------------- daily job
def run_forecasts(s_factory, symbols: list[str], watch: list[str], profile: str, refresh_days: int = 7,
                  progress: Callable[[str, float], None] = lambda m, f: None,
                  should_cancel: Callable[[], bool] = lambda: False, force: bool = False) -> str:
    """Rebuild base rates and sector history when older than `refresh_days`, log this week's forecasts
    for the watchlist and sectors, and resolve due ones."""
    from analytics.backtest import load_stock_data, load_universe
    from analytics.industries import economy_phase, industry_frame
    from analytics.signals import evaluate
    from analytics.valuation import key_numbers

    summary = []
    with s_factory() as s:
        age = base_rates_age(s)
    if force or age is None or (date.today() - age).days >= refresh_days:
        with s_factory() as s:  # reads only while scoring history
            data = load_universe(s, symbols, lambda m, f: progress(m, f * 0.2), should_cancel)
            bench = load_stock_data(s, "SPY")
            macro = load_all_macro(s)
        starts = [pd.Timestamp(sd.dates[260]) for sd in data.values() if len(sd.dates) > 260]
        if not starts:
            raise ValueError("Not enough stored history to build base rates.")
        start, end = min(starts), pd.Timestamp(date.today())
        recs = build_base_rates(data, macro, start, end, lambda m, f: progress(m, 0.2 + f * 0.6), should_cancel)
        table = summarise(recs)
        progress("Sector phase history", 0.85)
        with s_factory() as s:
            hist = sector_history(s, data, macro, bench, start, end)
        with s_factory() as s:
            store_base_rates(s, table, date.today())
            store_sector_history(s, hist)
        summary.append(f"base rates from {len(recs):,} past outcomes of {recs['symbol'].nunique()} stocks "
                       f"({start.date()} to {end.date()}), {len(hist)} sector-months")
    progress("Logging forecasts", 0.95)
    logged = 0
    with s_factory() as s:
        econ = economy_phase(s)["phase"]
        for sym in watch:
            res = evaluate(s, sym)
            if not res or profile not in res:
                continue
            a = res[profile]
            logged += log_stock_forecast(s, sym, profile, a.score, econ, stock_outlook(s, a.score, profile, econ),
                                         key_numbers(s, sym).price)
        pooled, per = phase_odds(s)
        sec = industry_frame(s, "sector")
        for r in sec[sec["market"] == "US"].itertuples() if not sec.empty else []:
            o = sector_outlook(r.phase if isinstance(r.phase, str) else None, r.name, pooled, per)
            if o:
                logged += log_sector_forecast(s, "US", r.name, r.phase, o)
        resolved = resolve_due(s)
    summary.append(f"{logged} forecasts logged, {resolved} resolved")
    return "; ".join(summary)


__all__ = ["HORIZONS", "BANDS", "MIN_SAMPLES", "band_of", "build_base_rates", "summarise", "store_base_rates",
           "stock_outlook", "sector_history", "phase_odds", "sector_outlook", "log_stock_forecast",
           "log_sector_forecast", "resolve_due", "track_record", "run_forecasts", "base_rates_age"]
