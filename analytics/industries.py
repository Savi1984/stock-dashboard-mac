"""Industries: sector taxonomy, daily valuation snapshots, sector/industry statistics, cycle
phases and peer context for signals (v2 FR-30..FR-35, FR-38).

Stocks are grouped per market (US, SGX, HKEX), because each market is compared with its own
benchmark. Sectors use GICS names; industries use the price provider's industry names, which
are the same for every market. A sector's cycle phase is a rule-based label with the reasons
behind it, not a forecast.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Callable

import pandas as pd
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from analytics.adjust import adjust
from analytics.data import latest_snapshot, load_dividends, load_fundamentals, load_prices, load_splits
from analytics.indicators import pct_change_over
from analytics.valuation import eps_fx, eps_series, key_numbers, pe_series
from db.models import IndustrySnapshot, MacroSeries, Ticker, ValuationSnapshot

log = logging.getLogger(__name__)

GICS_SECTORS = (
    "Communication Services", "Consumer Discretionary", "Consumer Staples", "Energy", "Financials",
    "Health Care", "Industrials", "Information Technology", "Materials", "Real Estate", "Utilities",
)
YAHOO_TO_GICS = {  # Yahoo and Nasdaq sector names -> GICS
    "Technology": "Information Technology",
    "Financial Services": "Financials",
    "Healthcare": "Health Care",
    "Consumer Cyclical": "Consumer Discretionary",
    "Consumer Defensive": "Consumer Staples",
    "Basic Materials": "Materials",
    "Finance": "Financials",  # Nasdaq's names
    "Telecommunications": "Communication Services",
}
BOOK_VALUE_SECTORS = ("Financials", "Real Estate")  # P/E is a weak measure here (FR-40)
BENCHMARK_SECTOR = "Benchmark"

PHASES = ("Early", "Mid", "Late", "Downturn")
PHASE_HELP = {
    "Early": "Recovering: beaten-down group starting to outperform, earnings turning up.",
    "Mid": "Expanding: outperforming with solid, rising earnings growth.",
    "Late": "Maturing: past leader losing momentum, earnings growth slowing.",
    "Downturn": "Contracting: underperforming with falling or weakening earnings.",
    "Mixed": "The evidence points two ways (e.g. prices lag but earnings are strong); no single phase.",
}
RETURNS = {"ret_1m": 30, "ret_3m": 91, "ret_6m": 182, "ret_12m": 365}
MIN_PEERS = 5  # below this an industry is too small to compare with; the sector is used instead
FRED_SERIES = {"T10Y2Y": "Yield curve (10-year minus 2-year Treasury, %)",
               "UNRATE": "Unemployment rate (%)",
               "INDPRO": "Industrial production index"}
CONSUMER_SERIES = {"RSAFS": "Retail sales ($m)", "PCE": "Personal consumption spending ($bn)",
                   "REVOLSL": "Revolving consumer credit, mostly credit cards ($m)",
                   "DRCCLACBS": "Credit card delinquency rate (%)", "UMCSENT": "Consumer sentiment (index)"}
# Days from a value's date until FRED publishes it, so past readings use only released data
RELEASE_LAG = {"T10Y2Y": 1, "UNRATE": 35, "INDPRO": 47, "RSAFS": 47, "PCE": 60, "REVOLSL": 68, "UMCSENT": 30,
               "DRCCLACBS": 150}
CONSUMER_SECTORS = ("Consumer Discretionary", "Consumer Staples")

Progress = Callable[[str, float], None]


def normalize_sector(name: str | None) -> str | None:
    if not name or not name.strip():
        return None
    n = name.strip()
    return YAHOO_TO_GICS.get(n, n)


# ---------------------------------------------------------------- per-stock figures
def _growth_at(eps: pd.Series, when: pd.Timestamp) -> float | None:
    """Trailing EPS published by `when` vs the figure published about a year before it."""
    cur = eps[eps.index <= when]
    if cur.empty:
        return None
    base = eps[eps.index <= cur.index[-1] - pd.Timedelta(days=300)]
    if base.empty or base.iloc[-1] == 0:
        return None
    g = (float(cur.iloc[-1]) - float(base.iloc[-1])) / abs(float(base.iloc[-1]))
    return max(-1.0, min(3.0, g))


def stock_stats(s: Session, symbol: str, years: int = 10) -> dict | None:
    """Valuation and return figures for one stock, from stored data."""
    since = date.today() - timedelta(days=int(365.25 * years) + 30)
    prices = load_prices(s, symbol, since)
    if len(prices) < 30:
        return None
    divs, splits = load_dividends(s, symbol, since), load_splits(s, symbol, since)
    fund = load_fundamentals(s, symbol)
    fx = eps_fx(s, symbol)
    adj = adjust(prices, divs, splits)
    k = key_numbers(s, symbol)
    out = {"price": k.price, "market_cap": k.market_cap, "pe": k.pe, "eps_ttm": k.eps_ttm,
           "forward_pe": k.forward_pe, "peg": k.peg, "earnings_yield": k.earnings_yield,
           "price_to_book": k.price_to_book, "dividend_yield": k.dividend_yield, "pe_pct_own": None}
    pe = pe_series(adj, fund, fx).dropna()
    if k.pe and len(pe) >= 250:
        out["pe_pct_own"] = float((pe < k.pe).mean())
    for col, days in RETURNS.items():
        out[col] = pct_change_over(adj["adj_close"], days)
    eps = eps_series(fund, fx)
    if not eps.empty:
        out["eps_growth"] = _growth_at(eps, eps.index[-1])
        out["eps_growth_prev"] = _growth_at(eps, eps.index[-1] - pd.Timedelta(days=60))
    # attention and quality inputs (hidden-gems screen)
    tail = prices.tail(20)
    traded = (tail["close"] * tail["volume"]).dropna()
    out["dollar_volume"] = float(traded.median()) if len(traded) >= 10 else None
    snap = latest_snapshot(s, symbol)
    for key, metric in (("analysts", "numberOfAnalystOpinions"), ("inst_pct", "heldPercentInstitutions"),
                        ("roe", "returnOnEquity"), ("profit_margin", "profitMargins"),
                        ("debt_to_equity", "debtToEquity"), ("fcf", "freeCashflow")):
        out[key] = snap.get(metric)
    inputs = [out.get(k) for k in COVERAGE_FIELDS]
    out["coverage"] = sum(v is not None for v in inputs) / len(inputs)
    return out


COVERAGE_FIELDS = ("pe", "roe", "profit_margin", "debt_to_equity", "fcf", "analysts", "inst_pct", "dollar_volume",
                   "eps_growth", "market_cap")
ATTENTION_INPUTS = ("analysts", "dollar_volume", "inst_pct", "market_cap")  # more of each = more followed


def attention_scores(df: pd.DataFrame) -> pd.Series:
    """0 (least followed) .. 1 (most) within each market: the average percentile rank of analyst
    coverage, traded value, institutional ownership and size; needs at least two of the four."""
    if df.empty:
        return pd.Series(dtype=float)
    ranks = df.groupby("market")[list(ATTENTION_INPUTS)].rank(pct=True)
    score = ranks.mean(axis=1)
    return score.where(ranks.notna().sum(axis=1) >= 2)


# ---------------------------------------------------------------- economy (FRED)
def load_macro(s: Session, series_id: str) -> pd.Series:
    rows = s.execute(select(MacroSeries.date, MacroSeries.value).where(MacroSeries.series_id == series_id)
                     .order_by(MacroSeries.date)).all()
    if not rows:
        return pd.Series(dtype=float)
    return pd.Series([r[1] for r in rows], index=pd.to_datetime([r[0] for r in rows]), dtype=float)


def load_all_macro(s: Session) -> dict[str, pd.Series]:
    return {sid: load_macro(s, sid) for sid in {**FRED_SERIES, **CONSUMER_SERIES}}


def as_of(series: dict[str, pd.Series], when) -> dict[str, pd.Series]:
    """Each series cut to what had been published by `when` (None = everything)."""
    if when is None:
        return series
    t = pd.Timestamp(when)
    return {k: v[v.index <= t - pd.Timedelta(days=RELEASE_LAG.get(k, 45))] for k, v in series.items()}


def _pick(points: dict[str, float]) -> str | None:
    """Highest-scoring phase; "Mixed" when the top two are level (conflicting evidence)."""
    if not any(points.values()):
        return None
    ranked = sorted(points.values(), reverse=True)
    if ranked[0] == ranked[1]:
        return "Mixed"
    return max(points, key=points.get)


def economy_phase(s: Session) -> dict:
    return economy_phase_from(load_all_macro(s))


def economy_phase_from(series: dict[str, pd.Series], when=None) -> dict:
    """US business-cycle phase from FRED data: unemployment, industrial production, yield curve
    (as published by `when`, or the latest)."""
    series = as_of(series, when)
    load = lambda sid: series.get(sid, pd.Series(dtype=float))  # noqa: E731
    points = dict.fromkeys(PHASES, 0.0)
    reasons: list[dict] = []

    def add(phase: str, pts: float, text: str) -> None:
        points[phase] += pts
        reasons.append({"supports": phase, "points": pts, "text": text})

    dates = []
    u = load("UNRATE")
    if len(u) >= 25:
        ma3 = u.rolling(3).mean()
        sahm = float(ma3.iloc[-1] - ma3.iloc[-13:-1].min())
        dates.append(u.index[-1])
        if sahm >= 0.5:
            add("Downturn", 2, f"Unemployment ({u.iloc[-1]:.1f}%) has risen {sahm:.1f} points above its 12-month "
                               "low on a 3-month average (Sahm rule: this has marked the start of recessions).")
        elif sahm >= 0.2:
            add("Late", 1, f"Unemployment ({u.iloc[-1]:.1f}%) is starting to rise: {sahm:.1f} points above its "
                           "12-month low.")
        elif u.iloc[-1] < u.iloc[-7] - 0.2 and float(u.iloc[-24:].max() - u.iloc[-1]) > 0.5:
            add("Early", 1, f"Unemployment ({u.iloc[-1]:.1f}%) is falling from a recent high "
                            f"({u.iloc[-24:].max():.1f}%).")
        else:
            add("Mid", 0.5, f"Unemployment is low and steady ({u.iloc[-1]:.1f}%).")
    p = load("INDPRO")
    if len(p) >= 16:
        yoy, yoy_prev = float(p.iloc[-1] / p.iloc[-13] - 1), float(p.iloc[-4] / p.iloc[-16] - 1)
        dates.append(p.index[-1])
        trend = f"industrial production {yoy * 100:+.1f}% a year (3 months earlier {yoy_prev * 100:+.1f}%)"
        if yoy < 0:
            add("Early" if yoy > yoy_prev else "Downturn", 1,
                ("Recovering: " if yoy > yoy_prev else "Shrinking: ") + trend + ".")
        else:
            add("Mid" if yoy >= yoy_prev else "Late", 1,
                ("Growing faster: " if yoy >= yoy_prev else "Growth slowing: ") + trend + ".")
    c = load("T10Y2Y").dropna()
    if len(c) >= 30:
        now = float(c.iloc[-1])
        dates.append(c.index[-1])
        inverted_recently = bool((c[c.index >= c.index[-1] - pd.Timedelta(days=365)] < 0).any())
        if now < 0:
            add("Late", 1, f"Yield curve is inverted (10y - 2y = {now:+.2f}%), typical late in a cycle.")
        elif inverted_recently:
            add("Late", 0.5, f"Yield curve turned positive again ({now:+.2f}%) after an inversion in the last "
                             "year; recessions have often begun after this.")
            add("Downturn", 0.5, "Recent un-inversion of the yield curve.")
        elif now > 1.0:
            add("Early", 0.5, f"Yield curve is steep ({now:+.2f}%), typical of a recovery.")
        else:
            add("Mid", 0.5, f"Yield curve is positive ({now:+.2f}%).")
    return {"phase": _pick(points), "points": points, "reasons": reasons,
            "as_of": max(dates).date().isoformat() if dates else None}


# ---------------------------------------------------------------- consumer health (v2 FR-81..FR-83)
def _yoy(x: pd.Series, back: int = 0) -> float | None:
    """Year-on-year change of a monthly (or quarterly) series, `back` observations ago."""
    x = x.dropna()
    per_year = 4 if len(x) > 1 and (x.index[-1] - x.index[-2]).days > 60 else 12
    i = len(x) - 1 - back
    return float(x.iloc[i] / x.iloc[i - per_year] - 1) if i - per_year >= 0 and x.iloc[i - per_year] else None


def _consumer_score(series: dict[str, pd.Series]) -> tuple[float | None, list[dict]]:
    parts: list[tuple[float, str]] = []
    spend = [g for g in (_yoy(series.get("RSAFS", pd.Series(dtype=float))),
                         _yoy(series.get("PCE", pd.Series(dtype=float)))) if g is not None]
    if spend:
        g = sum(spend) / len(spend)
        parts.append((1 if g > 0.04 else 0.5 if g > 0.02 else -1 if g < 0 else 0,
                      f"Spending (retail sales and consumption) up {g * 100:.1f}% on a year ago."))
    credit = _yoy(series.get("REVOLSL", pd.Series(dtype=float)))
    if credit is not None:
        parts.append((0.5 if 0 < credit <= 0.08 else -0.5 if credit < 0 else 0,
                      f"Revolving (credit card) debt {credit * 100:+.1f}% on a year ago"
                      + (" - borrowing heavily." if credit > 0.08 else " - paying down." if credit < 0 else ".")))
    dq = series.get("DRCCLACBS", pd.Series(dtype=float)).dropna()
    if len(dq) >= 5:
        ch = float(dq.iloc[-1] - dq.iloc[-5])
        parts.append((1 if ch <= -0.2 else -1 if ch >= 0.3 else 0,
                      f"Credit card delinquency {dq.iloc[-1]:.2f}% ({ch:+.2f} points on a year ago)."))
    sent = _yoy(series.get("UMCSENT", pd.Series(dtype=float)))
    if sent is not None:
        parts.append((0.5 if sent > 0.05 else -0.5 if sent < -0.1 else 0,
                      f"Consumer sentiment {sent * 100:+.0f}% on a year ago."))
    if not parts:
        return None, []
    return sum(p[0] for p in parts) / len(parts), [{"score": p[0], "text": p[1]} for p in parts]


def consumer_health_from(series: dict[str, pd.Series], when=None) -> dict:
    """Consumer health from spending, card debt, delinquencies and sentiment: Strong / Okay / Weak, with
    the direction versus three months earlier."""
    now = as_of(series, when)
    score, reasons = _consumer_score(now)
    if score is None:
        return {"label": None, "score": None, "trend": None, "reasons": []}
    ref = pd.Timestamp(when) if when is not None else max(v.index.max() for v in now.values() if len(v))
    before, _ = _consumer_score(as_of(series, ref - pd.Timedelta(days=91)))
    trend = None if before is None else "improving" if score > before + 0.1 else "weakening" if score < before - 0.1 else "steady"
    label = "Strong" if score >= 0.35 else "Weak" if score <= -0.2 else "Okay"
    return {"label": label, "score": round(score, 2), "trend": trend, "reasons": reasons}


def consumer_health(s: Session) -> dict:
    return consumer_health_from(load_all_macro(s))


# ---------------------------------------------------------------- sector phase
def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:+.1f}%"


def sector_phase(row: dict, economy: dict | None = None, consumer: dict | None = None) -> tuple[str | None, list[dict]]:
    """Cycle phase for a sector from relative strength, members' earnings trend and the economy
    (and, for consumer sectors, consumer health)."""
    points = dict.fromkeys(PHASES, 0.0)
    reasons: list[dict] = []

    def add(phase: str, pts: float, text: str) -> None:
        points[phase] += pts
        reasons.append({"supports": phase, "points": pts, "text": text})

    rs3, rs12 = row.get("excess_3m"), row.get("excess_12m")
    if rs3 is not None and rs12 is not None:
        if rs3 > 0 and rs12 < 0:
            add("Early", 1.5, f"Turning up: beat the market by {_pct(rs3)} over 3 months after trailing it by "
                              f"{_pct(-rs12)} over 12 months.")
        elif rs3 > 0:
            add("Mid", 1.5, f"Leading: ahead of the market over 3 months ({_pct(rs3)}) and 12 months ({_pct(rs12)}).")
        elif rs12 > 0:
            add("Late", 1.5, f"Fading: behind the market over 3 months ({_pct(rs3)}) after leading over 12 months "
                             f"({_pct(rs12)}).")
        else:
            add("Downturn", 1.5, f"Lagging: behind the market over 3 months ({_pct(rs3)}) and 12 months "
                                 f"({_pct(rs12)}).")
    elif rs3 is not None:
        add("Mid" if rs3 > 0 else "Downturn", 0.75, f"{'Ahead of' if rs3 > 0 else 'Behind'} the market by "
                                                    f"{_pct(abs(rs3))} over 3 months.")
    g, gp = row.get("eps_growth"), row.get("eps_growth_prev")
    if g is not None and gp is not None:
        trend = f"median earnings growth {_pct(g)} a year, {'up' if g > gp else 'down'} from {_pct(gp)}"
        if g < 0.05:
            add("Early" if g > gp else "Downturn", 1, ("Earnings recovering: " if g > gp else "Earnings weak: ")
                + trend + ".")
        else:
            add("Mid" if g > gp else "Late", 1, ("Earnings strong and rising: " if g > gp
                                                 else "Earnings growth slowing: ") + trend + ".")
    elif g is not None:
        if g >= 0.05:
            add("Mid", 0.5, f"Median earnings growth {_pct(g)} a year.")
        elif g < 0:
            add("Downturn", 0.5, f"Median earnings falling {_pct(g)} a year.")
    if economy and economy.get("phase") in PHASES:
        add(economy["phase"], 0.5, f"The US economy looks {economy['phase'].lower()}-cycle (FRED data); "
                                   "sector cycles tend to follow it.")
    if consumer and consumer.get("label"):
        lab, trend = consumer["label"], consumer.get("trend") or "steady"
        phase = {("Strong", "weakening"): "Late", ("Okay", "weakening"): "Late", ("Okay", "improving"): "Early",
                 ("Weak", "improving"): "Early", ("Weak", "steady"): "Downturn", ("Weak", "weakening"): "Downturn"
                 }.get((lab, trend), "Mid")
        add(phase, 0.5, f"Consumer health is {lab.lower()} and {trend} (spending, card debt and delinquencies).")
    return _pick(points), reasons


# ---------------------------------------------------------------- daily build
def _aggregate(g: pd.DataFrame, bench: dict | None) -> dict:
    def med(col):
        v = g[col].dropna()
        return float(v.median()) if len(v) else None

    def mean(col):
        v = g[col].dropna()
        return float(v.mean()) if len(v) else None

    row = {"members": int(len(g)), "median_pe": med("pe"), "median_yield": med("dividend_yield"),
           "eps_growth": med("eps_growth"), "eps_growth_prev": med("eps_growth_prev")}
    for col in RETURNS:
        row[col] = mean(col)  # equal-weight group return
    for col in ("ret_3m", "ret_6m", "ret_12m"):
        b = (bench or {}).get(col)
        row["excess_" + col[4:]] = row[col] - b if row[col] is not None and b is not None else None
    return row


def build_snapshots(s: Session, snap_date: date | None = None, progress: Progress = lambda m, f: None,
                    should_cancel: Callable[[], bool] = lambda: False) -> dict:
    """Compute today's valuation snapshot for every stored stock, then sector/industry statistics."""
    from ingestion.universe import MARKET_BENCHMARKS

    snap_date = snap_date or date.today()
    ts = list(s.execute(select(Ticker.symbol, Ticker.market, Ticker.sector, Ticker.industry, Ticker.currency)))
    stocks = [t for t in ts if t.sector != BENCHMARK_SECTOR]
    rows: list[dict] = []
    for i, t in enumerate(stocks):
        if should_cancel():
            break
        if i % 25 == 0:  # reads only in this loop, so progress (another connection) never waits
            progress(f"Valuation {i}/{len(stocks)}", i / max(len(stocks), 1) * 0.9)
        try:
            st = stock_stats(s, t.symbol)
        except Exception:  # noqa: BLE001 - one bad stock must not stop the build
            log.exception("stock stats failed", extra={"symbol": t.symbol})
            continue
        if st is None:
            continue
        rows.append({"snap_date": snap_date, "symbol": t.symbol, "market": t.market, "sector": t.sector,
                     "industry": t.industry, "currency": t.currency, **st})
    if rows:
        att = attention_scores(pd.DataFrame(rows))
        for row, a in zip(rows, att):
            row["attention"] = None if pd.isna(a) else float(a)
            s.merge(ValuationSnapshot(**row))
    s.commit()
    progress("Industry statistics", 0.92)

    bench: dict[str, dict] = {}
    for market, sym in MARKET_BENCHMARKS.items():
        try:
            prices = load_prices(s, sym, date.today() - timedelta(days=400))
            if len(prices) >= 30:
                adj = adjust(prices, load_dividends(s, sym), load_splits(s, sym))
                bench[market] = {c: pct_change_over(adj["adj_close"], d) for c, d in RETURNS.items()}
        except Exception:  # noqa: BLE001
            log.exception("benchmark returns failed", extra={"symbol": sym})
    macro = load_all_macro(s)
    economy, consumer = economy_phase_from(macro), consumer_health_from(macro)
    s.execute(delete(IndustrySnapshot).where(IndustrySnapshot.snap_date == snap_date))
    groups = 0
    df = pd.DataFrame(rows)
    if not df.empty:
        for market, mdf in df.groupby("market"):
            for level in ("sector", "industry"):
                for name, g in mdf.dropna(subset=[level]).groupby(level):
                    agg = _aggregate(g, bench.get(market))
                    phase, reasons = (sector_phase(agg, economy, consumer if name in CONSUMER_SECTORS else None)
                                      if level == "sector" and agg["members"] >= 3 else (None, None))
                    parent = g["sector"].mode()
                    s.add(IndustrySnapshot(snap_date=snap_date, market=market, level=level, name=name,
                                           sector=None if level == "sector" or parent.empty else parent.iloc[0],
                                           phase=phase, reasons=reasons, **agg))
                    groups += 1
    s.commit()
    return {"stocks": len(rows), "groups": groups, "economy": economy.get("phase")}


# ---------------------------------------------------------------- reading
def latest_date(s: Session, model=ValuationSnapshot) -> date | None:
    return s.scalar(select(func.max(model.snap_date)))


def valuation_frame(s: Session, snap_date: date | None = None) -> pd.DataFrame:
    snap_date = snap_date or latest_date(s)
    if snap_date is None:
        return pd.DataFrame()
    cols = [c.name for c in ValuationSnapshot.__table__.columns]
    rows = s.execute(select(ValuationSnapshot).where(ValuationSnapshot.snap_date == snap_date)).scalars().all()
    return pd.DataFrame([{c: getattr(r, c) for c in cols} for r in rows], columns=cols)


def industry_frame(s: Session, level: str = "sector", snap_date: date | None = None) -> pd.DataFrame:
    snap_date = snap_date or latest_date(s, IndustrySnapshot)
    if snap_date is None:
        return pd.DataFrame()
    cols = [c.name for c in IndustrySnapshot.__table__.columns]
    rows = s.execute(select(IndustrySnapshot).where(IndustrySnapshot.snap_date == snap_date,
                                                    IndustrySnapshot.level == level)).scalars().all()
    return pd.DataFrame([{c: getattr(r, c) for c in cols} for r in rows], columns=cols)


def _share_below(values: pd.Series, v: float) -> float:
    return float((values < v).mean())


def _text(v) -> str | None:
    return v if isinstance(v, str) and v else None


def _context(row: pd.Series, df: pd.DataFrame, phases: dict) -> dict:
    """Where one stock stands among its peers (same market, same industry or else sector)."""
    same_market = df[(df["market"] == row["market"]) & (df["symbol"] != row["symbol"])]
    industry, sector = _text(row.get("industry")), _text(row.get("sector"))
    group, level = None, None
    if industry:
        peers = same_market[same_market["industry"] == industry]
        if peers["pe"].notna().sum() >= MIN_PEERS:
            group, level = industry, "industry"
    if group is None and sector:
        peers = same_market[same_market["sector"] == sector]
        group, level = sector, "sector"
    if group is None:
        return {}
    ctx = {"group": group, "level": level, "market": row["market"], "sector": sector,
           "peers": int(len(peers))}
    pes = peers["pe"].dropna()
    if pd.notna(row.get("pe")) and len(pes) >= MIN_PEERS - 1:
        ctx.update(pe=float(row["pe"]), pe_pct=_share_below(pes, row["pe"]), median_pe=float(pes.median()),
                   pe_peers=int(len(pes)))
    pbs = peers["price_to_book"].dropna()
    if pd.notna(row.get("price_to_book")) and len(pbs) >= MIN_PEERS - 1:
        ctx.update(pb=float(row["price_to_book"]), pb_pct=_share_below(pbs, row["price_to_book"]),
                   median_pb=float(pbs.median()), pb_peers=int(len(pbs)))
    r6 = peers["ret_6m"].dropna()
    if pd.notna(row.get("ret_6m")) and len(r6) >= MIN_PEERS - 1:
        ctx.update(ret_6m=float(row["ret_6m"]), ret6_pct=_share_below(r6, row["ret_6m"]),
                   ret6_peers=int(len(r6)))
    ph = phases.get((row["market"], sector))
    if ph:
        ctx.update(phase=ph["phase"], phase_reasons=ph["reasons"])
    return ctx


def _phases(s: Session) -> dict:
    sec = industry_frame(s, "sector")
    if sec.empty:
        return {}
    return {(r.market, r.name): {"phase": r.phase, "reasons": r.reasons or []}
            for r in sec.itertuples() if isinstance(r.phase, str) and r.phase}


def peer_context_all(s: Session) -> dict[str, dict]:
    """Peer context for every stock in the latest snapshot (one query; used by the daily screen)."""
    df = valuation_frame(s)
    if df.empty:
        return {}
    phases = _phases(s)
    return {r["symbol"]: _context(r, df, phases) for _, r in df.iterrows()}


def peer_context(s: Session, symbol: str) -> dict:
    df = valuation_frame(s)
    if df.empty or symbol not in set(df["symbol"]):
        return {}
    row = df[df["symbol"] == symbol].iloc[0]
    return _context(row, df, _phases(s))


# ---------------------------------------------------------------- charts
def peer_pe_median(s: Session, symbols: list[str], years: int = 10) -> pd.Series:
    """Median P/E of a group of stocks over time (weekly), for the ticker page chart (FR-37)."""
    since = date.today() - timedelta(days=int(365.25 * years))
    series = {}
    for sym in symbols:
        prices = load_prices(s, sym, since)
        if len(prices) < 30:
            continue
        adj = adjust(prices, load_dividends(s, sym, since), load_splits(s, sym, since))
        pe = pe_series(adj, load_fundamentals(s, sym), eps_fx(s, sym)).dropna()
        if len(pe):
            series[sym] = pe.resample("W").last()
    if not series:
        return pd.Series(dtype=float)
    df = pd.DataFrame(series)
    return df.median(axis=1).where(df.notna().sum(axis=1) >= 3).dropna()


def group_index(s: Session, symbols: list[str], days: int = 365) -> pd.Series:
    """Equal-weight total-return index of a group (rebalanced daily), starting at 1."""
    since = date.today() - timedelta(days=days + 10)
    rets = {}
    for sym in symbols:
        prices = load_prices(s, sym, since)
        if len(prices) < 20:
            continue
        adj = adjust(prices, load_dividends(s, sym, since), load_splits(s, sym, since))
        rets[sym] = adj["adj_close"].pct_change()
    if not rets:
        return pd.Series(dtype=float)
    r = pd.DataFrame(rets).mean(axis=1).fillna(0.0)
    r = r[r.index >= r.index[-1] - pd.Timedelta(days=days)]
    return (1 + r).cumprod()
