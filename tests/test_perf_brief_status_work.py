"""`brief` and `status` on a big log: the work they do is counted, never timed.

Counted per command on a synthetic fixture log (a real project's is 216k events in ~2000
shards): events parsed from the shard bytes, folds of the log into a State, git subprocesses.
A count does not move with host load, and every one of these was once a multiple of what a
single pass needs (B-perf-brief-status-warm).
"""

from __future__ import annotations

import contextlib
import io
import subprocess
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.infra.log import _parse as P
from ddflow.infra.log import _read as R
from ddflow.services import logfixture
from ddflow.surfaces.cli import main


@pytest.fixture
def project(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    logfixture.generate(tmp_path / ".ddflow" / "events", 1500, seed=5)
    return tmp_path


@pytest.fixture(autouse=True)
def _cold_caches():
    P.clear_parse_cache()
    yield
    P.clear_parse_cache()


def _count_parses(monkeypatch) -> dict[str, int]:
    """Events parsed from shard bytes: every line handed to `_parse_event`."""
    n = {"parsed": 0}
    real = P._parse_event

    def counting(line):
        n["parsed"] += 1
        return real(line)

    monkeypatch.setattr(P, "_parse_event", counting)
    return n


def _run(repo: Path, *argv: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
        main(["--repo", str(repo), "--agent", "tester", *argv])
    return out.getvalue()


def test_a_reread_after_an_append_parses_only_the_append(project, monkeypatch):
    """The parse cache is capped (`max_cached_events`) for a long-lived server; one command's
    scope already holds the whole log in its memo, so inside it the cap must not make the
    second read after an append parse every shard again."""
    cfg = Config.load(project)
    cfg.log.max_cached_events = 10  # far below the log: the old code kept nothing
    log = EventLog(project, "tester", log_cfg=cfg.log)
    other = EventLog(project, "someone-else", log_cfg=cfg.log)
    parsed = _count_parses(monkeypatch)
    with R.read_memo():
        first = len(log.read_all())
        cold = parsed["parsed"]
        assert cold >= first
        other.append("task.added", "TNEW", {"title": "t"})
        grown = len(log.read_all()) - first  # the append, and what the log adds beside it
        assert grown >= 1
        assert parsed["parsed"] - cold <= grown + 2  # the appended lines alone, not the log


def test_what_a_scope_kept_past_the_ceiling_is_gone_when_it_ends(project):
    """A long-lived server must still end every call at its memory ceiling."""
    cfg = Config.load(project)
    cfg.log.max_cached_events = 10
    log = EventLog(project, "tester", log_cfg=cfg.log)
    with R.read_memo():
        log.read_all()
        assert P._cached_events() > 10  # held for the scope
    assert P._cached_events() <= 10
    assert log.dir not in P._MERGED


def _count_folds(monkeypatch) -> dict[str, int]:
    """Folds of the log into a State, wherever a module imported `fold` by name."""
    import sys

    from ddflow.core import model

    n = {"folds": 0}
    real = model.fold

    def counting(*a, **k):
        n["folds"] += 1
        return real(*a, **k)

    for mod in list(sys.modules.values()):
        if mod is not None and getattr(mod, "fold", None) is real:
            monkeypatch.setattr(mod, "fold", counting)
    return n


@pytest.mark.parametrize("cmd", [("brief",), ("status",), ("status", "--full")])
def test_a_read_command_folds_the_log_once(project, monkeypatch, cmd):
    _run(project, *cmd)  # the cold run builds the index (and a first brief plans an upgrade)
    folds = _count_folds(monkeypatch)
    _run(project, *cmd)
    assert folds["folds"] <= 1  # was 2 for brief: `load` folded, then the store folded again


def test_an_append_during_status_does_not_fold_the_log_again(project, monkeypatch):
    """Another agent appends while the command runs (a live project always has one): `status`
    must answer from the events it folded, not read the log again and fold that."""
    from ddflow.api import _base

    _run(project, "status")
    folds = _count_folds(monkeypatch)
    other = EventLog(project, "someone-else")
    real = _base.localize
    hit = {"n": 0}

    def appending(st, log, now):
        if not hit["n"]:
            hit["n"] += 1
            other.append("task.added", "TNEW", {"title": "t"})
        return real(st, log, now)

    monkeypatch.setattr(_base, "localize", appending)
    _run(project, "status")
    assert hit["n"] == 1
    assert folds["folds"] <= 1


def test_the_log_signals_parse_each_gate_timestamp_once(monkeypatch):
    """Four log-derived signals once walked the whole log each and parsed every gate
    outcome's timestamp for each: counted in timestamp parses, never in seconds."""
    from datetime import UTC, datetime

    from ddflow.core import progress as PR
    from ddflow.core.events import Event
    from ddflow.services import flowstate

    now = 1_800_000_000.0
    ts = datetime.fromtimestamp(now - 60, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    events = [
        Event(
            kind="gate.failed" if i % 3 == 0 else "gate.passed",
            subject=f"T{i}",
            data={"gate": "ci"},
            lamport=i + 1,
            ts=ts,
        )
        for i in range(300)
    ]
    seen = {"n": 0}
    real = PR.epoch

    def counting(value):
        seen["n"] += 1
        return real(value)

    monkeypatch.setattr(PR, "epoch", counting)
    signals = flowstate._log_signals(events, now)
    assert signals["gate_failure_rate"] == pytest.approx(1 / 3)
    assert seen["n"] <= len(events)  # was three times that
