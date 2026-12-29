import json
import re
import subprocess
from datetime import timedelta

import pytest
from sqlalchemy import select

from db.models import Digest, News, utcnow
from db.session import session_scope
from ingestion import ai
from ingestion.jobs import JobRunner


class FakeBackend:
    name = "fake"

    def __init__(self):
        self.calls = []

    def complete(self, system, prompt):
        self.calls.append((system, prompt))
        if system == ai.SUMMARY_SYSTEM:
            ids = re.findall(r'<article id="(\d+)">', prompt)
            return json.dumps({i: f"summary {i}" for i in ids}), "fake-model"
        return "Nothing material.", "fake-model"


def add_news(db_path, n, days_ago, tag=""):
    with session_scope(db_path) as s:
        for i in range(n):
            s.add(News(symbol="AAPL", headline=f"h{days_ago}-{i}", url=f"https://n/{days_ago}/{i}{tag}",
                       published_at=utcnow() - timedelta(days=days_ago, minutes=i), provider="m"))


@pytest.fixture
def aapl(ingestor):
    ingestor.add_ticker("AAPL")
    return ingestor


def test_articles_summarised_once_and_only_recent(aapl, db_path):
    add_news(db_path, 8, 1)
    add_news(db_path, 3, 30)  # too old
    be = FakeBackend()
    with session_scope(db_path) as s:
        n = ai.summarize_articles(s, "AAPL", be, recent_days=7, limit=40, fetch=lambda url: "x" * 300)
    assert n == 8 and len(be.calls) == 2  # batches of 6
    with session_scope(db_path) as s:
        assert ai.summarize_articles(s, "AAPL", be, 7, 40, fetch=lambda u: "x" * 300) == 0
        old = s.scalars(select(News).where(News.headline.like("h30-%"))).all()
        assert all(x.ai_summary is None for x in old)
    assert len(be.calls) == 2  # nothing re-sent


def test_headline_only_fallback_marked(aapl, db_path):
    add_news(db_path, 1, 1)
    with session_scope(db_path) as s:
        ai.summarize_articles(s, "AAPL", FakeBackend(), 7, 40, fetch=lambda u: None)
        assert s.scalar(select(News.ai_summary)).endswith("(from headline only)")


def test_unparseable_reply_marks_attempted(aapl, db_path):
    add_news(db_path, 2, 1)

    class Garbage(FakeBackend):
        def complete(self, system, prompt):
            return "sorry", "m"

    with session_scope(db_path) as s:
        assert ai.summarize_articles(s, "AAPL", Garbage(), 7, 40, fetch=lambda u: None) == 0
        assert all(x.ai_summarized_at for x in s.scalars(select(News)))


def test_daily_summary_written_once_for_past_days_and_refreshed_today(aapl, db_path):
    add_news(db_path, 2, 2)
    add_news(db_path, 1, 0)
    be = FakeBackend()
    with session_scope(db_path) as s:
        written = ai.daily_summaries(s, "AAPL", be, recent_days=7)
        assert written >= 2
        body = s.scalars(select(Digest)).first().body
        assert "**Sources**" in body and "https://n/" in body
        assert ai.daily_summaries(s, "AAPL", be, 7) == 0  # nothing new
    add_news(db_path, 1, 0, tag="b")  # new item today -> today's summary is rewritten
    with session_scope(db_path) as s:
        assert ai.daily_summaries(s, "AAPL", be, 7) == 1


def test_job_stops_calling_ai_once_unavailable(aapl, db_path, monkeypatch):
    aapl.add_ticker("MSFT")
    calls = []

    def fake_run(s, sym, cfg, should_cancel):
        calls.append(sym)
        raise ai.AIUnavailable("usage limit reached")

    monkeypatch.setattr(ai, "run_for_ticker", fake_run)
    runner = JobRunner(db_path=db_path, ingestor_factory=lambda: aapl)
    job_id = runner.start("ai", ["AAPL", "MSFT"])
    runner.wait(30)
    j = runner.current()
    assert j.id == job_id and calls == ["AAPL"]
    assert "usage limit reached" in j.message
    assert set(json.loads(j.failed_symbols)) == {"AAPL", "MSFT"}


def test_claude_code_backend_runs_without_tools(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        out = {"type": "result", "subtype": "success", "is_error": False, "result": "OK",
               "modelUsage": {"claude-haiku-5-5": {}}}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")

    monkeypatch.setattr(ai.subprocess, "run", fake_run)
    text, model = ai.ClaudeCodeBackend(exe="claude.exe").complete("sys", "untrusted article")
    assert (text, model) == ("OK", "claude-haiku-5-5")
    cmd = seen["cmd"]
    assert cmd[cmd.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in cmd and "--safe-mode" in cmd and "-p" in cmd
    assert "untrusted article" not in cmd and seen["kw"]["input"] == "untrusted article"


def test_claude_code_error_raises_unavailable(monkeypatch):
    out = {"type": "result", "subtype": "error_during_execution", "is_error": True,
           "result": "Claude usage limit reached"}
    monkeypatch.setattr(ai.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout=json.dumps(out), stderr=""))
    with pytest.raises(ai.AIUnavailable, match="usage limit"):
        ai.ClaudeCodeBackend(exe="claude.exe").complete("s", "p")
