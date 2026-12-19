"""B38f7effd99: one coherent event-log load and fold per command or read scope.

The counters are the contract here: ``read_all`` counts entries into the public read
operation, ``uncached`` counts reads that actually visit shard contents, and ``folds``
counts State construction. They intentionally distinguish a memo hit from a new read.
"""

from __future__ import annotations

import contextlib
import io
import subprocess
from pathlib import Path

import pytest

from ddflow.api import _base as base
from ddflow.api import lifecycle
from ddflow.api._base import _load, events_of, load_scope
from ddflow.api.reporting import overview
from ddflow.config import Config
from ddflow.core import records
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.infra.log import _read as read
from ddflow.infra.log._parse import _PARSE_CACHE, _Parsed, clear_parse_cache
from ddflow.services import logfixture
from ddflow.services.approvals import request as approval_request
from ddflow.services.approvals.canon import Canon
from ddflow.surfaces.cli import main


@pytest.fixture
def project(tmp_path: Path) -> Path:
    # The parse cache and its events ceiling are process-wide: what an earlier test left in
    # it (parsed shards of directories long gone) counts against this one, and a read that
    # finds the ceiling reached re-parses whole shards (B02fcdff086).
    clear_parse_cache()
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    logfixture.generate(tmp_path / ".ddflow" / "events", 500, seed=5)
    yield tmp_path
    clear_parse_cache()


@pytest.fixture
def crowded_cache():
    """What earlier tests of the same process leave behind: a cache already past the ceiling."""
    gone = Path("/nonexistent/earlier-test/events/agent.jsonl")
    _PARSE_CACHE[gone] = _Parsed(0, "", [object()] * 250_000, 0, gen=object())
    yield
    _PARSE_CACHE.pop(gone, None)


def _run(repo: Path, *argv: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
        main(["--repo", str(repo), "--agent", "tester", *argv])
    return out.getvalue()


@contextlib.contextmanager
def _counts(monkeypatch: pytest.MonkeyPatch):
    counts = {"read_all": 0, "uncached": 0, "folds": 0}
    real_read = EventLog.read_all
    real_uncached = read._ReadMixin._read_all_uncached
    real_init = records.State.__init__

    def counted_read(self, *args, **kwargs):
        counts["read_all"] += 1
        return real_read(self, *args, **kwargs)

    def counted_uncached(self, *args, **kwargs):
        counts["uncached"] += 1
        return real_uncached(self, *args, **kwargs)

    def counted_init(self, *args, **kwargs):
        counts["folds"] += 1
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(EventLog, "read_all", counted_read)
    monkeypatch.setattr(read._ReadMixin, "_read_all_uncached", counted_uncached)
    monkeypatch.setattr(records.State, "__init__", counted_init)
    yield counts


def test_b38_read_verbs_load_and_fold_once(project: Path, monkeypatch):
    """The unfixed code measures next 3/2/1, show 2/2/3, status 3/1/1."""
    done = next(
        i.id
        for i in fold(EventLog(project, "tester").read_all()).items.values()
        if i.state == "done"
    )
    for argv in (
        ("next", "--json"),
        ("show", done, "--json"),
        ("status", "--json"),
        ("board", "--json"),
    ):
        with _counts(monkeypatch) as got:
            _run(project, *argv)
        assert got["read_all"] == 1, (argv, got)
        assert got["uncached"] == 1, (argv, got)
        if argv[0] == "show":
            # A completed item's ledger intentionally rebuilds its completion-time and
            # current item-only projections; these are not extra whole-log folds.
            assert 1 <= got["folds"] <= 3, (argv, got)
        else:
            assert got["folds"] == 1, (argv, got)


def test_b38_empty_status_does_not_mistake_empty_events_for_a_cache_miss(repo, monkeypatch):
    with _counts(monkeypatch) as got:
        code = _run(repo, "status", "--json")

    assert '"tasks"' in code
    assert got == {"read_all": 1, "uncached": 1, "folds": 1}


def test_b38_released_heartbeat_reuses_its_loaded_events(project: Path, monkeypatch):
    """The released no-op path read the log three times before this regression test."""
    item = "T-single-load-heartbeat"
    EventLog(project, "worker").append(
        "task.added", item, {"title": "heartbeat fixture", "globs": ["trel.py"]}
    )
    claimed = lifecycle.claim(project, item, agent="worker", no_worktree=True)
    assert claimed.exit == 0, claimed.reason
    released = lifecycle.release(project, item, agent="worker")
    assert released.exit == 0, released.reason

    with _counts(monkeypatch) as got:
        out = lifecycle.heartbeat(project, item, agent="worker")

    assert out.exit == 0 and out.data["renewed"] is False
    assert got == {"read_all": 1, "uncached": 1, "folds": 1}


def test_b38_scoped_state_reloads_after_an_append(project: Path, monkeypatch):
    _scoped_reload_parses_only_the_tail(project, monkeypatch)


def test_b38_scoped_reload_parses_only_the_tail_whatever_earlier_tests_cached(
    crowded_cache, project: Path, monkeypatch
):
    """B02fcdff086: an earlier test's leftovers in the process-wide cache must not turn the
    reload into a whole-log parse (the fixture hands each test an empty cache)."""
    _scoped_reload_parses_only_the_tail(project, monkeypatch)


def _scoped_reload_parses_only_the_tail(project: Path, monkeypatch):
    parsed_bytes = []
    real_parse = read._parse_lines

    def count_parse(raw, *args, **kwargs):
        parsed_bytes.append(len(raw))
        return real_parse(raw, *args, **kwargs)

    with load_scope():
        _log, _cfg, before = _load(project, "tester")
        assert _load(project, "tester")[2] is before
        assert _load(project, "another-agent")[2] is not before
        EventLog(project, "writer").append(
            "task.added", "T-appended-after-load", {"title": "must be visible"}
        )
        monkeypatch.setattr(read, "_parse_lines", count_parse)
        _log, _cfg, after = _load(project, "tester")

    assert after is not before
    assert after.event_count > before.event_count
    assert "T-appended-after-load" in after.items
    whole_bytes = sum(
        shard.stat().st_size for shard in (project / ".ddflow" / "events").glob("*.jsonl")
    )
    assert 0 < sum(parsed_bytes) < whole_bytes


def test_b38_tick_append_after_fold_invalidates_the_scoped_state(project: Path, monkeypatch):
    appended = []

    def write_during_tick(ctx):
        if not appended:
            EventLog(ctx.repo, "ticker").append(
                "task.added", "T-appended-by-load-tick", {"title": "next load must see this"}
            )
            appended.append(True)

    from ddflow.services import ticks

    monkeypatch.setattr(ticks, "run_due", write_during_tick)

    with load_scope():
        _log, _cfg, before = _load(project, "tester")
        _log, _cfg, after = _load(project, "tester")

    assert appended == [True]
    assert after is not before
    assert "T-appended-by-load-tick" in after.items


def test_b38_unreadable_signature_never_authorizes_reuse(project: Path, monkeypatch):
    with load_scope():
        _log, _cfg, before = _load(project, "tester")
        monkeypatch.setattr(EventLog, "read_signature", lambda self: None)
        _log, _cfg, after = _load(project, "tester")
        _log, _cfg, again = _load(project, "tester")

    assert after is not before
    assert again is not after


def test_b38_ticks_receive_the_loaded_events_as_a_lazy_callable(project: Path, monkeypatch):
    log, cfg, st = _load(project, "tester")
    from ddflow.services import ticks

    seen = []
    monkeypatch.setattr(ticks, "run_due", lambda ctx: seen.append(ctx.log_events()))

    base._run_ticks(project, log, cfg, st)

    assert seen == [events_of(st)]


def test_b38_status_facets_stay_on_one_version_when_log_grows(project: Path, monkeypatch):
    before = fold(EventLog(project, "reader").read_all())
    expected = len(before.tasks())
    real_plan = overview.plan_for

    def append_during_plan(*args, **kwargs):
        EventLog(project, "writer").append(
            "task.added", "T-status-mid-sequence", {"title": "next command sees this"}
        )
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(overview, "plan_for", append_during_plan)
    got = overview.status(project, full=True)

    assert got.data["tasks"]["total"] == expected
    assert "T-status-mid-sequence" not in {r["id"] for r in got.data["ready_now"]}
    assert overview.status(project, full=True).data["tasks"]["total"] == expected + 1


def test_b38_bounded_and_full_status_share_summary_facts(project: Path):
    from ddflow.core.progress import queue_totals

    log = EventLog(project, "bot")
    st = fold(log.read_all())
    canon = Canon(verb="grant.add", agent="bot", item="T1", target="critic", state="s")
    filed = approval_request.file(log, Config(), st, canon, reason="summary fixture")
    pending = asks_of(fold(log.read_all()))[filed.id]

    full = overview.status(project, full=True).data
    bounded = overview.status(project, full=False).data

    for key in ("tasks", "phases", "bugs", "approvals_pending"):
        assert bounded[key] == full[key], key
    expected = queue_totals(fold(log.read_all()))
    assert full["tasks"]["total"] == expected.total
    assert full["phases"] == expected.as_json()["phases"]
    assert full["bugs"] == expected.as_json()["bugs"]
    assert full["approvals_pending"][0]["id"] == filed.id
    assert full["approvals_pending"][0]["digest"] == pending["digest"]
    assert full["approvals_pending"][0]["expires_at"] == pending["expires_at"]
