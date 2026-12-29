"""Background job runner (FR-11..FR-17).

One worker thread at a time; all state lives in the `jobs` table so the UI and
the worker share only the database. The runner instance itself is held by
st.cache_resource so it survives Streamlit reruns.
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Callable

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from config import DB_PATH, load_settings
from db.models import Job, Ticker, utcnow
from db.session import session_scope
from ingestion.service import Cancelled, Ingestor

log = logging.getLogger(__name__)

JOB_TYPES = {
    "backfill": "Loading",
    "update": "Updating",
    "update_all": "Updating",
    "full_refresh": "Refreshing",
    "delete_data": "Deleting data",
    "remove": "Removing",
    "ai": "Summarising news",
    "universe": "Updating screening universe",
    "smart_money": "Updating smart money",
    "industries": "Building industries",
    "ideas": "Building ideas",
    "daily": "Daily run",
    "fx": "Updating FX rates",
    "backtest": "Backtesting",
    "trends": "Updating trends",
    "forecast": "Building forecasts",
    "alerts": "Checking alerts",
}
UPDATE_TYPES = ("backfill", "update", "update_all", "full_refresh")
PHASED = ("universe", "smart_money", "industries", "ideas", "daily", "backtest", "alerts", "trends", "forecast")  # progress is a percentage


class JobBusy(Exception):
    """Another job is running; data actions are blocked until it finishes (FR-14, FR-16)."""


class JobRunner:
    def __init__(self, db_path: Path | str = DB_PATH,
                 ingestor_factory: Callable[[], Ingestor] | None = None):
        self.db_path = db_path
        self.ingestor_factory = ingestor_factory or (lambda: Ingestor(db_path=db_path))
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._recover()

    # ------------------------------------------------------------------ state
    def _recover(self) -> None:
        """Jobs left 'running' by a previous process can never finish."""
        with session_scope(self.db_path) as s:
            s.execute(update(Job).where(Job.status == "running")
                      .values(status="interrupted", finished_at=utcnow(),
                              message="app restarted while running"))

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def current(self) -> Job | None:
        with session_scope(self.db_path) as s:
            return s.scalar(select(Job).order_by(Job.id.desc()).limit(1))

    def running_job(self) -> Job | None:
        with session_scope(self.db_path) as s:
            return s.scalar(select(Job).where(Job.status == "running").order_by(Job.id.desc()).limit(1))

    # ------------------------------------------------------------------ control
    def start(self, job_type: str, symbols: list[str] | None = None, **params) -> int:
        if job_type not in JOB_TYPES:
            raise ValueError(f"unknown job type {job_type}")
        with self._lock:
            if self.is_running() or self.running_job() is not None:
                raise JobBusy("another job is running")
            if job_type == "update_all":
                with session_scope(self.db_path) as s:
                    symbols = list(s.scalars(select(Ticker.symbol).where(Ticker.on_watchlist.is_(True))
                                             .order_by(Ticker.symbol)))
            symbols = [] if job_type in PHASED else list(dict.fromkeys(symbols or []))
            with session_scope(self.db_path) as s:
                job = Job(type=job_type, status="running", total=100 if job_type in PHASED else len(symbols), done=0,
                          started_at=utcnow(), params=json.dumps({"symbols": symbols, **params}))
                s.add(job)
                s.flush()
                job_id = job.id
            self._thread = threading.Thread(target=self._run, args=(job_id, job_type, symbols, params),
                                            name=f"job-{job_id}", daemon=True)
            self._thread.start()
            return job_id

    def cancel(self, job_id: int | None = None) -> None:
        with session_scope(self.db_path) as s:
            q = update(Job).where(Job.status == "running")
            if job_id:
                q = q.where(Job.id == job_id)
            s.execute(q.values(cancel_requested=True))

    def wait(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _cancel_requested(self, job_id: int) -> bool:
        with session_scope(self.db_path) as s:
            return bool(s.scalar(select(Job.cancel_requested).where(Job.id == job_id)))

    def _set(self, job_id: int, **values) -> None:
        with session_scope(self.db_path) as s:
            s.execute(update(Job).where(Job.id == job_id).values(**values))

    # ------------------------------------------------------------------ worker
    def _run(self, job_id: int, job_type: str, symbols: list[str], params: dict) -> None:
        if job_type == "backtest":
            return self._run_single(job_id, job_type, lambda progress, cancel: __import__(
                "analytics.backtest", fromlist=["execute_saved"]).execute_saved(
                self.db_path, int(params["run_id"]), progress, cancel))
        if job_type == "alerts":
            return self._run_single(job_id, job_type, lambda progress, cancel: self._check_alerts())
        if job_type in PHASED:
            return self._run_phased(job_id, job_type)
        log.info("job started", extra={"job_id": job_id, "type": job_type, "total": len(symbols)})
        failed: dict[str, str] = {}
        status = "done"
        try:
            ing = self.ingestor_factory()
            settings = load_settings()
            ai_cfg = settings.get("ai") or {}
            self._ai_block, self._ai_counts = None, [0, 0]
            should_cancel = lambda: self._cancel_requested(job_id)  # noqa: E731
            for i, sym in enumerate(symbols):
                if should_cancel():
                    status = "cancelled"
                    break
                self._set(job_id, current_symbol=sym, done=i)
                try:
                    errors = self._do(ing, job_type, sym, job_id, params, should_cancel, ai_cfg)
                    if errors:
                        failed[sym] = errors
                except Cancelled:
                    status = "cancelled"
                    break
                except Exception as exc:  # noqa: BLE001 - FR-15: log and continue
                    log.exception("ticker failed", extra={"job_id": job_id, "symbol": sym})
                    failed[sym] = str(exc) or exc.__class__.__name__
                self._set(job_id, done=i + 1, failed_symbols=json.dumps(failed) if failed else None)
            if status == "done" and job_type in UPDATE_TYPES + ("fx",):
                self._set(job_id, current_symbol="FX rates")
                fx_errors = ing.update_fx(str(settings.get("base_currency") or "SGD").upper(), job_id)
                if fx_errors and job_type == "fx":
                    failed.update({f"FX {k}": v for k, v in fx_errors.items()})
                elif fx_errors:
                    log.warning("fx update failed", extra={"job_id": job_id, "errors": fx_errors})
        except Exception as exc:  # noqa: BLE001
            log.exception("job crashed", extra={"job_id": job_id})
            status, failed["_job"] = "failed", str(exc)

        if status == "done" and failed and len(failed) >= max(len(symbols), 1):
            status = "failed"
        msg = {"done": f"{len(symbols) - len(failed)} of {len(symbols)} succeeded",
               "failed": "all tickers failed", "cancelled": "cancelled"}[status]
        if job_type == "fx":
            msg = "FX rates updated" if status == "done" else "FX update failed"
        if job_type == "ai" and status != "cancelled":
            msg = (f"{self._ai_counts[0]} articles and {self._ai_counts[1]} daily summaries written"
                   + (f" - stopped: {self._ai_block}" if self._ai_block else ""))
        if job_type in UPDATE_TYPES and status != "cancelled":
            try:
                self._check_alerts()
            except Exception:  # noqa: BLE001 - alerts never fail an update
                log.exception("alert check failed", extra={"job_id": job_id})
        self._set(job_id, status=status, finished_at=utcnow(), current_symbol=None, message=msg,
                  failed_symbols=json.dumps(failed) if failed else None)
        log.info("job finished", extra={"job_id": job_id, "status": status, "failed": list(failed)})

    def _progress_fn(self, job_id: int):
        last = {"pct": -1}

        def progress(msg: str, frac: float):
            pct = int(frac * 100)
            if pct != last["pct"] or msg:
                last["pct"] = pct
                try:
                    self._set(job_id, done=min(pct, 99), current_symbol=msg[:120])
                except OperationalError as exc:  # progress is cosmetic; never fail a job over it
                    log.warning("progress update skipped", extra={"job_id": job_id, "error": str(exc)})
        return progress

    def _run_single(self, job_id: int, job_type: str, fn) -> None:
        """A one-step job whose function reports progress and returns a summary line."""
        log.info("job started", extra={"job_id": job_id, "type": job_type})
        status, message, errors = "done", "", {}
        try:
            message = fn(self._progress_fn(job_id), lambda: self._cancel_requested(job_id)) or "done"
        except Cancelled:
            status, message = "cancelled", "cancelled"
        except Exception as exc:  # noqa: BLE001
            log.exception("job crashed", extra={"job_id": job_id})
            status, message, errors = "failed", str(exc), {"_job": str(exc)}
        self._set(job_id, status=status, finished_at=utcnow(), current_symbol=None, done=100,
                  message=message[:2000], failed_symbols=json.dumps(errors) if errors else None)
        log.info("job finished", extra={"job_id": job_id, "status": status})

    def _check_alerts(self) -> str:
        from analytics.alerts import evaluate_alerts

        with session_scope(self.db_path) as s:
            n = evaluate_alerts(s)
        return f"{n} new alert(s)"

    def _run_phased(self, job_id: int, job_type: str) -> None:
        from ingestion.daily import phases_for, run_phases

        log.info("job started", extra={"job_id": job_id, "type": job_type})
        status, summary, errors = "done", [], {}
        should_cancel = lambda: self._cancel_requested(job_id)  # noqa: E731
        progress = self._progress_fn(job_id)
        try:
            ing = self.ingestor_factory()
            summary, errors = run_phases(phases_for(job_type, ing, should_cancel, job_id), progress, should_cancel)
            if errors and len(errors) == len(summary):
                status = "failed"
        except Cancelled:
            status = "cancelled"
        except Exception as exc:  # noqa: BLE001
            log.exception("job crashed", extra={"job_id": job_id})
            status, errors["_job"] = "failed", str(exc)
        self._set(job_id, status=status, finished_at=utcnow(), current_symbol=None, done=100,
                  message=("; ".join(summary) or status)[:2000],
                  failed_symbols=json.dumps(errors) if errors else None)
        log.info("job finished", extra={"job_id": job_id, "status": status, "errors": list(errors)})

    def _do(self, ing: Ingestor, job_type: str, sym: str, job_id: int, params: dict,
            should_cancel, ai_cfg: dict) -> str | None:
        if job_type in UPDATE_TYPES:
            res = ing.update(sym, job_id=job_id, full=(job_type == "full_refresh"),
                             should_cancel=should_cancel)
            if ai_cfg.get("enabled") and not res.failed:
                self._ai(ing, sym, ai_cfg, should_cancel)
            return "; ".join(f"{k}: {v}" for k, v in res.errors.items()) or None
        if job_type == "delete_data":
            ing.delete_data(sym, include_notes=bool(params.get("include_notes")))
            return None
        if job_type == "remove":
            ing.remove_ticker(sym, delete_data=bool(params.get("delete_data")),
                              include_notes=bool(params.get("include_notes", True)))
            return None
        if job_type == "ai":
            return self._ai(ing, sym, ai_cfg, should_cancel)
        raise ValueError(job_type)

    def _ai(self, ing: Ingestor, sym: str, cfg: dict, should_cancel) -> str | None:
        """Article and daily summaries for one ticker. Once the AI engine is unavailable
        (not signed in, usage limit, no key) the rest of the job skips it."""
        from ingestion import ai

        if self._ai_block:
            return self._ai_block
        try:
            with ing.session() as s:
                n_articles, n_days = ai.run_for_ticker(s, sym, cfg, should_cancel)
            self._ai_counts[0] += n_articles
            self._ai_counts[1] += n_days
            return None
        except ai.AIUnavailable as exc:
            self._ai_block = str(exc)
            log.warning("ai unavailable", extra={"symbol": sym, "error": str(exc)})
            return str(exc)
        except Exception as exc:  # noqa: BLE001 - summaries are optional
            log.warning("ai summaries failed", extra={"symbol": sym, "error": str(exc)})
            return str(exc)
