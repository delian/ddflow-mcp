"""PP-list-in-load-scope: `ddflow list` and `ddflow search` read and fold the log ONCE.

Their handlers do not go through `cliexec.run`, which opens the per-command load scope, so
each reader they called loaded the project again: `list bug` twice, `search` read the log
twice, and `list phase` brought the whole search index up to date to count tasks. The
counters are the contract, not seconds; what is printed must not change by a byte.
"""

from __future__ import annotations

import contextlib
import io
import subprocess
from pathlib import Path

import pytest

from ddflow.infra.log import EventLog
from ddflow.infra.log import _read as read
from ddflow.infra.log._parse import clear_parse_cache
from ddflow.surfaces.cli import main
from ddflow.surfaces.commands import viewers_search

BUGS = 4
VERBS = {
    "list bug": ("list", "bug"),
    "bug list by severity": ("bug", "list", "--sort", "severity"),
    "bug list, one severity": ("bug", "list", "--severity", "high"),
    "list task": ("list", "task"),
    "list phase": ("list", "phase"),
    "phase list, one phase": ("phase", "list", "--tasks", "P1"),
    "phase status": ("phase", "status", "P1"),
    "list lesson": ("list", "lesson"),
    "list research": ("list", "research"),
    "list session": ("list", "session"),
    "session list": ("session", "list"),
    "search": ("search", "upgrade"),
    "search, exact": ("search", "upgrade", "--exact"),
    "list search": ("list", "search", "--query", "upgrade"),
}


@pytest.fixture
def project(tmp_path: Path):
    clear_parse_cache()  # process-wide: an earlier test's shards count against its ceiling
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    log = EventLog(tmp_path, "w1")
    log.append("phase.added", "P1", {"title": "soft upgrade"})
    for i in range(6):
        log.append("task.added", f"T{i}", {"title": f"upgrade step {i}", "parent": "P1"})
    log.append("session.started", "s1", {"agent": "w1"})
    other = EventLog(tmp_path, "w2")
    for i in range(BUGS):
        other.append(
            "bug.found",
            f"B{i}",
            {"summary": f"upgrade fault {i}", "severity": ("high", "low")[i % 2]},
        )
    other.append("lesson.recorded", "L1", {"title": "upgrade in place", "rule": "r"})
    other.append(
        "research.recorded",
        "R1",
        {"question": "upgrade?", "claim": "c", "verdict": "THEORETICAL"},
    )
    yield tmp_path
    clear_parse_cache()


def _run(repo: Path, *argv: str) -> tuple[object, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(["--repo", str(repo), *argv])
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def counts(monkeypatch):
    """Whole-log reads that visited the shards, and folds, by whichever name `fold` is bound."""
    got = {"reads": 0, "folds": 0}
    from ddflow.api import _base
    from ddflow.infra.store import _projection
    from ddflow.services import logview

    real_read = read._ReadMixin._read_all_uncached

    def uncached(self, *a, **k):
        got["reads"] += 1
        return real_read(self, *a, **k)

    monkeypatch.setattr(read._ReadMixin, "_read_all_uncached", uncached)
    for module in (_base, _projection, logview):
        real = module.fold

        def fold(events, *a, _real=real, **k):
            got["folds"] += 1
            return _real(events, *a, **k)

        monkeypatch.setattr(module, "fold", fold)
    return got


@pytest.mark.parametrize("caller", ["--agent", "environment", "unnamed"])
@pytest.mark.parametrize("verb", VERBS)
def test_one_read_and_one_fold(project, counts, monkeypatch, verb, caller):
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    if caller == "environment":
        monkeypatch.setenv("DDFLOW_AGENT", "w1")
    named = ("--agent", "w1") if caller == "--agent" else ()
    code, out, err = _run(project, *named, *VERBS[verb])
    assert code == 0 and out, (verb, out, err)
    assert counts == {"reads": 1, "folds": 1}, (verb, caller)


def _without_the_scope(monkeypatch) -> None:
    for name in ("load_scope", "read_memo"):
        monkeypatch.setattr(viewers_search, name, contextlib.nullcontext)


@pytest.mark.parametrize(
    ("verb", "want"),
    [("list bug", {"reads": 2, "folds": 2}), ("search", {"reads": 2, "folds": 1})],
)
def test_the_counters_see_the_loads_the_scope_saves(project, counts, monkeypatch, verb, want):
    """Not blind: without the scope the same handler is counted at what it cost before."""
    _without_the_scope(monkeypatch)
    _run(project, "--agent", "w1", *VERBS[verb])
    assert counts == want


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("verb", VERBS)
def test_the_output_is_what_separate_loads_print(project, monkeypatch, verb, as_json):
    """Byte for byte: the scope shares a State, so a reader that changed it would show here."""
    argv = ("--agent", "w1", *(("--json",) if as_json else ()), *VERBS[verb])
    shared = _run(project, *argv)
    _without_the_scope(monkeypatch)
    assert _run(project, *argv) == shared


def test_listing_phases_does_not_build_the_search_index(project):
    code, out, _err = _run(project, "--agent", "w1", "list", "phase")
    assert code == 0 and "P1" in out and "0/6" in out
    assert not list((project / ".ddflow").glob("index.db*"))


def test_an_event_of_another_process_shows_in_the_next_command(project):
    assert "late" not in _run(project, "--agent", "w1", "list", "task")[1]
    EventLog(project, "w2").append("task.added", "late", {"title": "upgrade, added later"})
    assert "late" in _run(project, "--agent", "w1", "list", "task")[1]
    assert "late" in _run(project, "--agent", "w1", "search", "added later")[1]
