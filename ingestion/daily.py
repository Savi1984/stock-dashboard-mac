"""Multi-step background jobs: screening universe, smart money, industries, ideas, and the full daily run.

Each phase is independent: one failing (e.g. SEC_USER_AGENT not set) is reported and the
others still run. Progress is reported as a fraction so the status bar can show a percentage.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Callable

from sqlalchemy import func, select

from config import load_settings, load_smart_money
from db.models import Ticker, UniverseMember, utcnow
from ingestion.service import Cancelled, Ingestor

log = logging.getLogger(__name__)

PHASED_JOBS = {
    "universe": "Updating screening universe",
    "smart_money": "Updating smart money",
    "industries": "Building industries",
    "ideas": "Building ideas",
    "trends": "Updating trends",
    "forecast": "Building forecasts",
    "daily": "Daily run",
}

Progress = Callable[[str, float], None]


def _universe_phases(ing: Ingestor, settings: dict, should_cancel) -> list:
    from ingestion import universe as uni

    cfg = settings.get("ideas") or {}
    universes = list(cfg.get("universes") or [])

    def lists(p: Progress):
        with ing.session() as s:
            last = s.scalar(select(func.max(UniverseMember.updated_at)))
            have = set(s.scalars(select(UniverseMember.universe).distinct()))
            benches = set(s.scalars(select(UniverseMember.symbol).where(UniverseMember.universe.in_(["BENCH", "THEMES"]))))
            wanted = set(uni.BENCHMARKS) | {m["symbol"] for m in uni.theme_members()}
            if last and utcnow() - last < timedelta(days=7) and \
                    {u for u in universes if u in uni.FETCHERS} <= have and wanted <= benches:
                return "index lists are recent"
            res = uni.refresh_constituents(s, universes)
        return ", ".join(f"{k}: {v}" for k, v in res.items())

    def prices(p: Progress):
        with ing.session() as s:
            syms = uni.universe_symbols(s, universes)
            syms = [x for x in syms if not s.get(Ticker, x).on_watchlist]  # watchlist updates itself
        total = max(len(syms), 1)
        errs = ing.update_universe_prices(syms, should_cancel=should_cancel,
                                          progress=lambda i, sym: p(f"Prices {i}/{total}: {sym}", i / total))
        return f"{len(syms)} stocks, {len(errs)} without data"

    def fundamentals(p: Progress):
        with ing.session() as s:
            syms = [x for x in uni.universe_symbols(s, universes, include_benchmarks=False)
                    if not s.get(Ticker, x).on_watchlist]
        due = ing.fundamentals_due(syms, int(cfg.get("fundamentals_every_days") or 7))
        for i, sym in enumerate(due):
            if should_cancel():
                raise Cancelled()
            p(f"Fundamentals {i}/{len(due)}: {sym}", i / max(len(due), 1))
            ing.update(sym, categories=("fundamentals",), record_signals=False)
        return f"{len(due)} refreshed"

    return [("Index lists", lists), ("Universe prices", prices), ("Universe fundamentals", fundamentals)]


def _smart_phases(ing: Ingestor, settings: dict, should_cancel) -> list:
    from ingestion import smart_money as sm

    cfg = settings.get("smart_money") or {}
    sources = load_smart_money()

    def funds(p: Progress):
        with ing.session() as s:
            r = sm.update_funds(s, sources["funds"], int(cfg.get("funds_quarters") or 2), lambda m: p(m, 0.5))
        return f"{r['filings_added']} new 13F filings" + (f"; errors: {r['errors']}" if r["errors"] else "")

    def insiders(p: Progress):
        with ing.session() as s:
            r = sm.update_insiders(s, int(cfg.get("insider_backfill_days") or 30), sources["people"],
                                   lambda m: p(m, 0.5), should_cancel=should_cancel)
        return f"{r['trades']} insider transactions over {r['days']} days"

    def congress(p: Progress):
        with ing.session() as s:
            r = sm.update_congress(s, int(cfg.get("congress_backfill_days") or 120), lambda m: p(m, 0.5),
                                   should_cancel=should_cancel)
        return f"{r['trades']} House trades from {r['reports']} reports"

    def market_news(p: Progress):
        with ing.session() as s:
            n = sm.update_market_news(s, sources["market_news_topics"], lambda m: p(m, 0.5))
        ai_cfg = settings.get("ai") or {}
        if ai_cfg.get("enabled"):
            from ingestion import ai

            with ing.session() as s:
                ai.run_for_ticker(s, sm.MARKET, ai_cfg, should_cancel)
        return f"{n} new market headlines"

    def officials(p: Progress):
        from ingestion.oge import update_officials

        with ing.session() as s:
            r = update_officials(s, sources.get("administration") or [], lambda m: p(m, 0.5), should_cancel)
        return (f"{r['trades']} transactions from {r['documents']} new reports"
                + (f", {r['request_only']} only available on request" if r["request_only"] else "")
                + (f"; errors: {', '.join(r['errors'])}" if r["errors"] else ""))

    return [("13F holdings", funds), ("Insider trades", insiders), ("Congress trades", congress),
            ("Administration trades", officials), ("Market news", market_news)]


def _watchlist(ing: Ingestor) -> set[str]:
    with ing.session() as s:
        return set(s.scalars(select(Ticker.symbol).where(Ticker.on_watchlist.is_(True))))


def _industry_phases(ing: Ingestor, settings: dict, should_cancel) -> list:
    from analytics import industries as ind
    from ingestion.macro import update_macro

    cfg = settings.get("industries") or {}

    def macro(p: Progress):
        series = list((settings.get("macro") or {}).get("series") or ind.FRED_SERIES)
        with ing.session() as s:
            r = update_macro(s, series, lambda m: p(m, 0.5))
        failed = [k for k, v in r.items() if isinstance(v, str)]
        if failed and len(failed) == len(r):
            raise RuntimeError("; ".join(f"{k} {r[k]}" for k in failed))
        return f"{len(r) - len(failed)} of {len(r)} FRED series" + (f" (failed: {', '.join(failed)})" if failed else "")

    def classify(p: Progress):
        """Sector and industry for stocks that have none yet (capped per run: one provider call each)."""
        from db.models import SyncState

        limit = int(cfg.get("profiles_per_run") or 100)
        with ing.session() as s:
            todo = list(s.execute(select(Ticker.symbol, Ticker.market)
                                  .where(Ticker.industry.is_(None), func.coalesce(Ticker.sector, "") != ind.BENCHMARK_SECTOR,
                                         func.coalesce(Ticker.exchange, "") != "Manual")  # delisted, entered by hand
                                  .order_by(Ticker.on_watchlist.desc(), Ticker.symbol)))
            last = s.get(SyncState, "classify_last")
            last = last.value if last else None
        # watchlist first, then continue after where the last run stopped, so stocks the provider
        # has no industry for don't block the rest
        on_watchlist = _watchlist(ing)
        watch = [t for t in todo if t[0] in on_watchlist]
        rest = [t for t in todo if t not in watch]
        if last:
            rest = [t for t in rest if t[0] > last] + [t for t in rest if t[0] <= last]
        todo = watch + rest
        done = 0
        for i, (sym, market) in enumerate(todo[:limit]):
            if should_cancel():
                raise Cancelled()
            p(f"Classifying {i + 1}/{min(len(todo), limit)}: {sym}", i / max(min(len(todo), limit), 1))
            try:
                info, _ = ing.registry.fetch("fundamentals", market, "get_profile", sym)
            except Exception as exc:  # noqa: BLE001 - classification is best effort
                log.info("profile fetch failed", extra={"symbol": sym, "error": str(exc)})
                continue
            if info:
                ing.apply_profile(sym, info)
                done += 1
            with ing.session() as s:
                s.merge(SyncState(key="classify_last", value=sym, updated_at=utcnow()))
        left = max(len(todo) - limit, 0)
        return f"{done} classified" + (f", {left} left for the next run" if left else "")

    def build(p: Progress):
        with ing.session() as s:
            r = ind.build_snapshots(s, date.today(), p, should_cancel)
        return f"{r['stocks']} stocks in {r['groups']} groups; economy: {r['economy'] or 'n/a'}"

    return [("Macro data", macro), ("Classification", classify), ("Industries", build)]


def _trend_phases(ing: Ingestor, settings: dict, should_cancel) -> list:
    def themes(p: Progress):
        from analytics.trends import update_theme_stats
        from config import load_themes

        th = load_themes()
        with ing.session() as s:
            n = update_theme_stats(s, th)
        return f"{len(th)} themes, {n} theme-weeks updated"

    return [("Themes", themes)]


def _forecast_phases(ing: Ingestor, settings: dict, should_cancel, force: bool = False) -> list:
    def forecasts(p: Progress):
        from analytics.forecast import run_forecasts
        from ingestion import universe as uni

        universes = list((settings.get("ideas") or {}).get("universes") or [])
        with ing.session() as s:
            syms = uni.universe_symbols(s, universes, include_benchmarks=False)
            watch = sorted(_watchlist(ing))
        profile = settings.get("signal_profile") or "long_term"
        return run_forecasts(ing.session, sorted(set(syms) | set(watch)), watch, profile,
                             int((settings.get("forecast") or {}).get("refresh_days", 7)), p, should_cancel, force)

    return [("Forecasts", forecasts)]


def _idea_phases(ing: Ingestor, settings: dict, should_cancel) -> list:
    from analytics import ideas

    cfg = settings.get("ideas") or {}
    today = date.today()

    def score(p: Progress):
        with ing.session() as s:
            r = ideas.run_ideas(s, cfg, today, p, should_cancel)
        return f"{r['evaluated']} of {r['universe']} stocks scored"

    def pick_news(p: Progress):
        with ing.session() as s:
            syms = [x for x in ideas.pick_symbols(s, today) if not s.get(Ticker, x).on_watchlist]
        for i, sym in enumerate(syms):
            if should_cancel():
                raise Cancelled()
            p(f"News for picks {i}/{len(syms)}: {sym}", i / max(len(syms), 1))
            ing.update(sym, categories=("news",), record_signals=False)
        return f"news for {len(syms)} picks"

    def notes(p: Progress):
        if not cfg.get("ai_notes", True):
            return "AI notes off"
        from ingestion import ai

        backend = ai.get_backend(settings.get("ai") or {})
        with ing.session() as s:
            n = ideas.write_ai_notes(s, today, backend, p)
        return f"{n} AI notes"

    return [("Ideas", score), ("News for picks", pick_news), ("AI notes", notes)]


def _watchlist_phases(ing: Ingestor, settings: dict, should_cancel, job_id: int) -> list:
    def update_all(p: Progress):
        with ing.session() as s:
            syms = list(s.scalars(select(Ticker.symbol).where(Ticker.on_watchlist.is_(True)).order_by(Ticker.symbol)))
        failed = []
        for i, sym in enumerate(syms):
            if should_cancel():
                raise Cancelled()
            p(f"Watchlist {i + 1}/{len(syms)}: {sym}", i / max(len(syms), 1))
            res = ing.update(sym, job_id=job_id, should_cancel=should_cancel)
            if res.failed:
                failed.append(sym)
        return f"{len(syms) - len(failed)} of {len(syms)} updated" + (f" (failed: {', '.join(failed)})" if failed else "")

    def fx(p: Progress):
        errs = ing.update_fx(str(settings.get("base_currency") or "SGD").upper(), job_id)
        return "FX rates updated" + (f" (failed: {', '.join(errs)})" if errs else "")

    def summaries(p: Progress):
        ai_cfg = settings.get("ai") or {}
        if not ai_cfg.get("enabled"):
            return "AI summaries off"
        from ingestion import ai

        with ing.session() as s:
            syms = list(s.scalars(select(Ticker.symbol).where(Ticker.on_watchlist.is_(True))))
        backend = ai.get_backend(ai_cfg)
        n = [0, 0]
        for i, sym in enumerate(syms):
            p(f"AI summaries {i + 1}/{len(syms)}: {sym}", i / max(len(syms), 1))
            with ing.session() as s:
                a, d = ai.run_for_ticker(s, sym, ai_cfg, should_cancel, backend=backend)
            n[0] += a
            n[1] += d
        return f"{n[0]} article and {n[1]} daily summaries"

    def alerts(p: Progress):
        from analytics.alerts import evaluate_alerts

        with ing.session() as s:
            return f"{evaluate_alerts(s)} new alert(s)"

    return [("Watchlist", update_all), ("FX rates", fx), ("Alerts", alerts), ("Watchlist AI summaries", summaries)]


def phases_for(job_type: str, ing: Ingestor, should_cancel, job_id: int) -> list:
    settings = load_settings()
    if job_type == "universe":
        return _universe_phases(ing, settings, should_cancel)
    if job_type == "smart_money":
        return _smart_phases(ing, settings, should_cancel)
    if job_type == "industries":
        return _industry_phases(ing, settings, should_cancel)
    if job_type == "ideas":
        return _idea_phases(ing, settings, should_cancel)
    if job_type == "trends":
        return _trend_phases(ing, settings, should_cancel)
    if job_type == "forecast":
        return _forecast_phases(ing, settings, should_cancel, force=True)
    if job_type == "daily":
        return (_watchlist_phases(ing, settings, should_cancel, job_id)
                + _universe_phases(ing, settings, should_cancel)
                + _smart_phases(ing, settings, should_cancel)
                + _industry_phases(ing, settings, should_cancel)
                + _idea_phases(ing, settings, should_cancel)
                + _trend_phases(ing, settings, should_cancel)
                + _forecast_phases(ing, settings, should_cancel))
    raise ValueError(job_type)


def run_phases(phases: list, progress: Progress, should_cancel) -> tuple[list[str], dict[str, str]]:
    """Run phases in order; returns (summary lines, {phase: error})."""
    summary, errors = [], {}
    n = len(phases)
    for i, (name, fn) in enumerate(phases):
        if should_cancel():
            raise Cancelled()

        def sub(msg: str, frac: float, i=i):
            progress(msg, (i + max(0.0, min(frac, 1.0))) / n)

        progress(name, i / n)
        try:
            summary.append(f"{name}: {fn(sub)}")
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - report and continue with the next phase
            log.warning("phase failed", extra={"phase": name, "error": str(exc)})
            errors[name] = str(exc)
            summary.append(f"{name}: failed - {exc}")
    return summary, errors
