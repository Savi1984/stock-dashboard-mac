"""Shared UI pieces: the job status bar shown on every page (FR-12)."""
from __future__ import annotations

import json
from datetime import timedelta

import streamlit as st

from app.state import get_runner, start_job
from db.models import Alert, utcnow
from db.session import session_scope
from ingestion.jobs import JOB_TYPES, PHASED


@st.fragment(run_every=2)
def status_bar() -> None:
    runner = get_runner()
    job = runner.current()
    running = bool(job and job.status == "running")

    # Rerun the whole page when a job finishes (re-enables buttons, shows new data)
    # and, if enabled, each time another ticker completes (FR-13).
    was_running = st.session_state.get("_job_running", False)
    last_done = st.session_state.get("_job_done")
    st.session_state["_job_running"] = running
    st.session_state["_job_done"] = (job.id, job.done) if job else None
    if was_running and not running:
        st.rerun(scope="app")
    if running and st.session_state.get("live_refresh", True) and last_done is not None \
            and last_done[0] == job.id and job.done > last_done[1]:
        st.rerun(scope="app")

    if running:
        verb = JOB_TYPES.get(job.type, job.type)
        pos = min(job.done + 1, job.total) if job.total else 0
        if job.type in PHASED:
            label = f"{verb} {job.done}%: {job.current_symbol or '…'}"
        else:
            label = (f"{verb} {pos} of {job.total}: {job.current_symbol or '…'}" if job.total
                     else f"{verb}…")
        if job.cancel_requested:
            label += " (cancelling…)"
        c1, c2 = st.columns([8, 1], vertical_alignment="center")
        c1.progress(job.done / job.total if job.total else 0.0, text=label)
        if c2.button("Cancel", key="cancel_job", disabled=job.cancel_requested,
                     icon=":material/stop_circle:"):
            runner.cancel(job.id)
            st.rerun(scope="fragment")
        return

    if job is None or job.finished_at is None or utcnow() - job.finished_at > timedelta(hours=12):
        return
    failed = json.loads(job.failed_symbols) if job.failed_symbols else {}
    failed.pop("_job", None)
    if job.type in PHASED:
        with st.expander(f"Last job: {JOB_TYPES.get(job.type, job.type)}, {job.status}"
                         + (f" ({len(failed)} step(s) had problems)" if failed else ""),
                         icon=":material/warning:" if failed else ":material/check_circle:"):
            for line in (job.message or "").split("; "):
                st.markdown(f"- {line}")
        return
    text = f"Last job: **{job.type.replace('_', ' ')}**, {job.status}: {job.message or ''}"
    retryable = job.type in ("backfill", "update", "update_all", "full_refresh")
    if failed and retryable:
        c1, c2 = st.columns([8, 1], vertical_alignment="center")
        with c1.expander(f"{text}. Failed: {', '.join(failed)}", icon=":material/warning:"):
            for sym, err in failed.items():
                st.markdown(f"- **{sym}**: {err}")
        if c2.button("Retry failed", key="retry_failed", icon=":material/replay:"):
            retry_type = "full_refresh" if job.type == "full_refresh" else "update"
            start_job(retry_type, list(failed))
            st.rerun(scope="app")
    elif failed:
        with st.expander(f"{text}. Problems: {', '.join(failed)}", icon=":material/warning:"):
            for sym, err in failed.items():
                st.markdown(f"- **{sym}**: {err}")
    else:
        st.caption(text)


def alerts_panel() -> None:
    """New price and exit-rule alerts, shown on every page next to the status bar (FR-60, FR-61)."""
    from sqlalchemy import select, update

    from analytics.alerts import KIND_LABELS

    with session_scope() as s:
        new = list(s.scalars(select(Alert).where(Alert.state == "new").order_by(Alert.id.desc()).limit(50)))
    if not new:
        return
    with st.expander(f"🔔 {len(new)} new alert{'s' if len(new) > 1 else ''}: "
                     + ", ".join(sorted({a.symbol for a in new})[:6]), expanded=False):
        for a in new:
            c1, c2 = st.columns([10, 1], vertical_alignment="center")
            c1.markdown(f"**{KIND_LABELS.get(a.kind, a.kind)}** · {a.message} "
                        f":gray[({a.price_date or a.created_at:%Y-%m-%d})]")
            if c2.button("✕", key=f"dismiss_alert_{a.id}", help="Dismiss"):
                with session_scope() as s:
                    s.execute(update(Alert).where(Alert.id == a.id).values(state="dismissed"))
                st.rerun()
        if st.button("Mark all as seen", key="alerts_seen", icon=":material/done_all:"):
            with session_scope() as s:
                s.execute(update(Alert).where(Alert.state == "new").values(state="seen"))
            st.rerun()
