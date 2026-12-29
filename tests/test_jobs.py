import json
import threading

import pytest
from sqlalchemy import select

from db.models import Job, PriceDaily
from db.session import session_scope
from ingestion.jobs import JobBusy, JobRunner
from tests.conftest import MockPrices


@pytest.fixture
def runner(db_path, ingestor):
    return JobRunner(db_path=db_path, ingestor_factory=lambda: ingestor)


def job(db_path, job_id) -> Job:
    with session_scope(db_path) as s:
        return s.get(Job, job_id)


def test_update_all_continues_after_failure(runner, ingestor, db_path):
    for sym in ("AAA", "BBB", "CCC"):
        ingestor.add_ticker(sym)
    MockPrices.fail_symbols = {"BBB"}
    job_id = runner.start("update_all")
    runner.wait(30)
    j = job(db_path, job_id)
    assert j.status == "done" and j.done == j.total == 3
    assert list(json.loads(j.failed_symbols)) == ["BBB"]
    with session_scope(db_path) as s:
        assert set(s.scalars(select(PriceDaily.symbol).distinct())) == {"AAA", "CCC"}


def test_only_one_job_at_a_time_and_cancel(runner, ingestor, db_path, monkeypatch):
    ingestor.add_ticker("AAA")
    ingestor.add_ticker("BBB")
    gate, entered = threading.Event(), threading.Event()
    original = ingestor.update

    def slow_update(sym, **kw):
        entered.set()
        gate.wait(10)
        return original(sym, **kw)

    monkeypatch.setattr(ingestor, "update", slow_update)
    job_id = runner.start("update_all")
    assert entered.wait(10)
    with pytest.raises(JobBusy):
        runner.start("full_refresh", ["AAA"])
    runner.cancel(job_id)
    gate.set()
    runner.wait(30)
    j = job(db_path, job_id)
    assert j.status == "cancelled"
    assert j.done < 2


def test_restart_marks_running_jobs_interrupted(db_path):
    with session_scope(db_path) as s:
        s.add(Job(type="update", status="running", total=1))
    JobRunner(db_path=db_path)
    with session_scope(db_path) as s:
        assert s.scalar(select(Job.status)) == "interrupted"


def test_delete_job(runner, ingestor, db_path):
    ingestor.add_ticker("AAA")
    ingestor.update("AAA")
    job_id = runner.start("delete_data", ["AAA"], include_notes=False)
    runner.wait(30)
    assert job(db_path, job_id).status == "done"
    with session_scope(db_path) as s:
        assert s.scalar(select(PriceDaily).limit(1)) is None
