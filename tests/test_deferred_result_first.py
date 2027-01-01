"""The result of the whole suite is kept before anybody looks for the merge that broke it
(B-full-run-probes-failures-main-already-fixed, B-version-bump-loses-running-whole-suite-result).

On 2026-12-31 a run ended at 18:14 with 5 failures that main had repaired at 16:50. It searched until
20:11, ddflow's version had changed by then, the log refused the old process, and the result of
3.5 hours was gone."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest
from helpers import git as _git
from test_deferred_flaky import (  # noqa: F401 -- project: a fixture
    _bugs,
    _outcome,
    _pending,
    fails_on,
    project,
)
from test_deferred_history_walk import BAD, GUARD
from test_patch_skew_policy import _stamp

import ddflow
from ddflow.api import cirun
from ddflow.api import cirun_deferred as CD
from ddflow.core.events import SkewRefused
from ddflow.infra.log import EventLog
from ddflow.services import deferred as D
from ddflow.services.ci import deferred_run as DR
from ddflow.services.ci import scratch
from ddflow.services.ci.alone import Runs, Spent

GOOD = "def test_{0}():\n    assert True\n"


class Died(Exception):
    """The process is gone, or the log refuses it."""


@pytest.fixture
def suites(monkeypatch):
    """How often the whole suite ran; ``then`` is called when it has ended."""
    seen: list[str] = []
    real = CD.SuiteRun.execute

    class Suites(list):
        then = staticmethod(lambda: None)

    seen = Suites()

    def execute(self, gate, tree):
        got = real(self, gate, tree)
        seen.append(self.head)
        seen.then()
        return got

    monkeypatch.setattr(CD.SuiteRun, "execute", execute)
    return seen


def _commit(repo, name: str, text: str) -> None:
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", f"by hand: {name}")


@pytest.mark.parametrize("dies", ["in the search", "at the log"])
def test_a_run_that_dies_after_the_suite_is_recorded_by_the_next(
    repo, project, suites, monkeypatch, dies  # noqa: F811
):  # fmt: skip
    project("Q", {"q.py": "Q = 1\n"})
    project("BAD", {"tests/test_n.py": BAD.format("n")})

    def die(*_a, **_kw):
        raise Died("the log is newer")

    with monkeypatch.context() as broken:
        where = (D, "walk") if dies == "in the search" else (CD, "record")
        broken.setattr(*where, die)
        with pytest.raises(Died):
            cirun.deferred(repo, run=True)
    store = DR.store_for(repo)
    said = store.last_result()[1]
    assert said.startswith("failed, 1 failing; ")
    if dies == "at the log":
        assert "could not be recorded (Died: the log is newer)" in said and "next run" in said
    assert "1 failing" in cirun.deferred(repo).data["line"]
    project("LATER", {"later.py": "L = 1\n"})
    out = cirun.deferred(repo, run=True)
    assert len(suites) == 1, "the suite is not run again"
    assert out.data["state"] == "failed"
    assert (_outcome(repo, "Q"), _outcome(repo, "BAD")) == ("passed", "failed")
    assert _pending(repo) == ["LATER"], "it was not in the tested commit"
    assert store.finished() == {} and store.last_result()[1] == "failed, 1 failing"


def _reaper(mp) -> None:
    """Modules of two versions: what the clean-up loads late does not fit what is loaded."""

    def mixed(*_a, **_kw):
        raise ImportError("cannot import name 'NotOurs'")

    mp.setattr(scratch.TR, "reap_dead_active", mixed)


def _report_folder(mp) -> None:
    @contextmanager
    def stuck(**kw):
        with real(**kw) as tmp:
            yield tmp
        raise OSError("the folder cannot be removed")

    real = CD.fsio.TemporaryDirectory
    mp.setattr(CD.fsio, "TemporaryDirectory", stuck)


def _report(mp) -> None:
    def unreadable(self, *a, **kw):
        if self.name == "report":
            raise PermissionError(str(self))
        return real(self, *a, **kw)

    real = Path.read_text
    mp.setattr(Path, "read_text", unreadable)


def _output_log(mp) -> None:
    def full(*_a, **_kw):
        raise OSError("No space left on device")

    mp.setattr(CD.DRP, "keep", full)


@pytest.mark.parametrize("breaks", [_reaper, _report_folder, _report, _output_log])
@pytest.mark.parametrize("text, said", [(GOOD, "passed"), (BAD, "failed")])
def test_no_step_after_the_suite_can_lose_its_result(
    repo,
    project,  # noqa: F811
    suites,
    monkeypatch,
    breaks,
    text,
    said,
):
    """B02399d6b5e: 85 minutes of tests were lost when the clean-up of the scratch tree failed."""
    project("ONE", {"tests/test_n.py": text.format("n")})
    with monkeypatch.context() as broken:
        breaks(broken)
        with pytest.raises((ImportError, OSError)):
            cirun.deferred(repo, run=True)
    store = DR.store_for(repo)
    assert store.finished()["outcome"] == said and said in store.finished()["output"]
    # the per-test report too, when the step that broke came after it was read
    assert bool(store.finished()["report"]) == (breaks is not _report)
    suites.clear()  # a run that broke inside the suite's own call is not counted
    cirun.deferred(repo, run=True)
    assert not suites and _outcome(repo, "ONE") == said and store.finished() == {}


def test_a_passed_run_that_dies_at_the_log_is_not_lost(repo, project, suites, monkeypatch):  # noqa: F811
    project("Q", {"q.py": "Q = 1\n"})
    with monkeypatch.context() as broken:
        broken.setattr(CD, "record", lambda *_a, **_kw: (_ for _ in ()).throw(Died()))
        with pytest.raises(Died):
            cirun.deferred(repo, run=True)
    assert cirun.deferred(repo, run=True).data["state"] == "passed"
    assert len(suites) == 1 and _outcome(repo, "Q") == "passed"


def test_an_ended_run_is_due_at_once_and_is_taken_up_only_so_often(
    repo,
    project,  # noqa: F811
    suites,
    monkeypatch,
):
    project("Q", {"q.py": "Q = 1\n"})
    store = DR.store_for(repo)
    ask = {"now": 1.0, "interval_s": 9e9, "max_wait_s": 0, "idle": False}
    assert not DR.due_now(store, **ask)[0]
    with monkeypatch.context() as broken:
        broken.setattr(CD, "record", lambda *_a, **_kw: (_ for _ in ()).throw(Died()))
        for _ in range(1 + D.FINISHED_TRIES):
            assert not suites or DR.due_now(store, **ask)[0]
            with pytest.raises(Died):
                cirun.deferred(repo, run=True)
    assert len(suites) == 1 and not DR.due_now(store, **ask)[0]
    cirun.deferred(repo, run=True)
    assert len(suites) == 2, "a result nobody can record is tested anew"


def test_a_run_of_a_commit_main_no_longer_holds_is_dropped(repo, project, suites):  # noqa: F811
    project("Q", {"q.py": "Q = 1\n"})
    DR.store_for(repo).keep_finished({"head": "0" * 40, "outcome": "passed"})
    cirun.deferred(repo, run=True)
    assert len(suites) == 1 and _outcome(repo, "Q") == "passed"


def test_what_main_has_repaired_since_is_not_searched_and_files_no_bug(
    repo,
    project,  # noqa: F811
    suites,
    monkeypatch,
):
    project("P", {"tests/test_v.py": GUARD})
    project("BAD", {"bad_x": "x\n"})
    monkeypatch.setattr(D, "walk", lambda *_a: pytest.fail("there is nothing left to search"))

    def repair():
        _git(repo, "rm", "-q", "bad_x")
        _git(repo, "commit", "-qm", "repair")

    suites.then = repair
    out = cirun.deferred(repo, run=True)
    assert "repaired on main since" in out.reason and "test_v" in out.reason
    assert (_outcome(repo, "P"), _outcome(repo, "BAD")) == ("partial", "partial")
    assert _bugs(repo) == [] and sorted(_pending(repo)) == ["BAD", "P"]


def test_only_what_still_fails_is_searched(repo, project, suites):  # noqa: F811
    project("Q", {"q.py": "Q = 1\n"})
    project("ONE", {"tests/test_one.py": BAD.format("one")})
    project("TWO", {"tests/test_two.py": BAD.format("two")})
    suites.then = lambda: _commit(repo, "tests/test_one.py", "def test_one():\n    pass\n")
    out = cirun.deferred(repo, run=True)
    assert _outcome(repo, "TWO") == "failed" and _outcome(repo, "ONE") != "failed"
    assert "repaired on main since" in out.reason
    (bug,) = _bugs(repo)
    assert "test_two" in bug.title


def test_main_says_which_run_of_the_search_is_going(repo, project, suites, monkeypatch):  # noqa: F811
    project("Q", {"q.py": "Q = 1\n"})
    project("BAD", {"tests/test_n.py": BAD.format("n")})
    said: list[str] = []
    real = D.walk

    def walk(head, shas, failing, look, tree_of):
        def seen(tree, ids):
            got = look(tree, ids)
            said.append(DR.store_for(repo).last_result()[1])
            return got

        return real(head, shas, failing, seen, tree_of)

    monkeypatch.setattr(D, "walk", walk)
    cirun.deferred(repo, run=True)
    runs = [x.partition("test run ")[2] for x in said if "looking for the merge" in x]
    assert {"1 of at most 40", "2 of at most 40"} <= set(runs), said


def test_a_search_ends_with_its_time_and_begins_no_run_that_would_pass_it():
    clock = [0.0]
    heard: list[int] = []
    runs = Runs(40, 100, now=lambda: clock[0], taken=heard.append)
    for _ in range(3):
        runs.take()
        clock[0] += 30
    with pytest.raises(Spent, match="its time is up after 3 test runs: 90 s of 100"):
        runs.take()
    assert heard == [1, 2, 3]


def test_the_search_may_take_as_long_as_the_suite_did(repo, project, suites, monkeypatch):  # noqa: F811
    project("BAD", {"tests/test_n.py": BAD.format("n")})
    limits: list[float] = []
    real = CD.Runs

    def runs(cap, seconds=0, **kw):
        limits.append(seconds)
        return real(cap, seconds, **kw)

    monkeypatch.setattr(CD, "Runs", runs)
    monkeypatch.setattr(CD, "SEARCH_S", 0)
    cirun.deferred(repo, run=True)
    assert 0 < limits[-1] < 600


def test_a_newer_ddflow_records_what_the_older_one_was_refused(repo, project, suites, monkeypatch):  # noqa: F811
    """What happened: the version was bumped while the suite ran."""
    project("Q", {"q.py": "Q = 1\n"})
    project("BAD", {"tests/test_n.py": BAD.format("n")})
    suites.then = lambda: _stamp(repo, "99.0.0", ddflow.FORMAT_LEVEL)
    with pytest.raises(SkewRefused):
        cirun.deferred(repo, run=True)
    assert "SkewRefused" in DR.store_for(repo).last_result()[1]
    monkeypatch.setattr(ddflow, "__version__", "99.0.0")
    cirun.deferred(repo, run=True)
    assert len(suites) == 1
    assert (_outcome(repo, "Q"), _outcome(repo, "BAD")) == ("passed", "failed")


def test_a_test_that_is_gone_from_main_was_not_repaired(repo, project, suites):  # noqa: F811
    """Nobody saw it pass: the search goes on and finds who broke it."""
    project("Q", {"q.py": "Q = 1\n"})
    project("BAD", {"tests/test_n.py": BAD.format("n")})

    def remove():
        _git(repo, "rm", "-q", "tests/test_n.py")
        _git(repo, "commit", "-qm", "the test is gone")

    suites.then = remove
    out = cirun.deferred(repo, run=True)
    assert "repaired" not in out.reason and _outcome(repo, "BAD") == "failed"


def _events(repo, kind: str) -> list:
    return [e for e in EventLog(repo).read_all() if e.kind == kind]


@pytest.mark.parametrize("dies_at", ["the second merge", "the bug", "the end"])
def test_nothing_is_recorded_twice_and_all_of_it_for_the_tested_commit(
    repo,
    project,  # noqa: F811
    suites,
    monkeypatch,
    dies_at,
):
    project("Q", {"q.py": "Q = 1\n"})
    project("BAD", {"tests/test_n.py": BAD.format("n")})
    where, name, calls = {
        "the second merge": (CD, "record", 1),
        "the bug": (CD, "bug_found", 0),
        "the end": (D.Store, "drop_finished", 0),
    }[dies_at]
    real, seen = getattr(where, name), []

    def die(*a, **kw):
        seen.append(1)
        if len(seen) > calls:
            raise Died("gone")
        return real(*a, **kw)

    with monkeypatch.context() as broken:
        broken.setattr(where, name, die)
        with pytest.raises(Died):
            cirun.deferred(repo, run=True)
    project("LATER", {"later.py": "L = 1\n"})
    cirun.deferred(repo, run=True)
    tested = suites[0]
    settled = [e for k in ("gate.passed", "gate.failed") for e in _events(repo, k)]
    assert sorted(e.subject for e in settled if e.subject in ("Q", "BAD")) == ["BAD", "Q"]
    assert all(b.failed_sha in suites for b in _bugs(repo))
    if dies_at != "the end":
        assert len(suites) == 1 and len(_bugs(repo)) == 1
        assert {e.data["suite_run"]["sha"] for e in _events(repo, "bug.found")} == {tested}
        assert _outcome(repo, "LATER") == "partial"
    else:  # its merges were settled: LATER does not wait behind it
        assert len(suites) == 2


def test_a_run_whose_merges_wait_no_longer_stands_in_nobodys_way(repo, project, suites):  # noqa: F811
    project("Q", {"q.py": "Q = 1\n"})
    cirun.deferred(repo, run=True)
    store = DR.store_for(repo)
    store.keep_finished({"head": suites[0], "outcome": "passed"})
    project("NEXT", {"next.py": "N = 1\n"})
    cirun.deferred(repo, run=True)
    assert _outcome(repo, "NEXT") == "passed" and len(suites) == 2 and store.finished() == {}


@pytest.mark.parametrize("how", ["fixed", "stopped failing"])
def test_a_bug_closed_before_the_run_is_taken_up_again_stays_closed(
    repo,
    project,  # noqa: F811
    suites,
    monkeypatch,
    how,
):
    """This very run filed it; its second telling is no new failure."""
    project("BAD", {"tests/test_n.py": BAD.format("n")})
    with monkeypatch.context() as broken:
        broken.setattr(CD, "record", lambda *_a, **_kw: (_ for _ in ()).throw(Died()))
        with pytest.raises(Died):
            cirun.deferred(repo, run=True)
    (bug,) = _bugs(repo)
    log = EventLog(repo)
    if how == "fixed":
        log.append("bug.fixed", bug.id, {"regression_tests": ["tests/test_n.py::test_n"]})
    else:
        gone = {"failed_sha": bug.failed_sha, "failed_run": bug.failed_run, "passed_sha": "f" * 40}
        log.append("bug.stopped_failing", bug.id, {**gone, "runs": ["r1"]})
    cirun.deferred(repo, run=True)
    assert len(suites) == 1 and _outcome(repo, "BAD") == "failed"
    assert _bugs(repo) == [] and len(_events(repo, "bug.found")) == 1
    assert _events(repo, "bug.reopened") == []


def test_a_flaky_tests_bug_closed_before_the_run_is_taken_up_again_stays_closed(
    repo,
    project,  # noqa: F811
    suites,
    monkeypatch,
    tmp_path,
):
    project("ADDS", {"tests/test_f.py": fails_on(tmp_path, "f", 1)})
    project("AFTER", {"a.py": "A = 1\n"})
    with monkeypatch.context() as broken:
        broken.setattr(CD, "record", lambda *_a, **_kw: (_ for _ in ()).throw(Died()))
        with pytest.raises(Died):
            cirun.deferred(repo, run=True)
    (bug,) = _bugs(repo)
    EventLog(repo).append("bug.fixed", bug.id, {"regression_tests": bug.test_ids})
    cirun.deferred(repo, run=True)
    assert _outcome(repo, "AFTER") == "passed"
    assert _bugs(repo) == [] and len(_events(repo, "bug.found")) == 1


def test_an_old_bug_that_names_no_test_ids_is_sighted_once_by_a_run(
    repo,
    project,  # noqa: F811
    suites,
    monkeypatch,
):
    title = f"{D.BUG_TITLE}tests/test_n.py fails (1 test(s))"
    EventLog(repo).append("bug.found", "BOLD", {"title": title, "summary": title})
    project("BAD", {"tests/test_n.py": BAD.format("n") + "\n\n" + BAD.format("m")})
    with monkeypatch.context() as broken:
        broken.setattr(CD, "record", lambda *_a, **_kw: (_ for _ in ()).throw(Died()))
        with pytest.raises(Died):
            cirun.deferred(repo, run=True)
    _filed, sighted = _events(repo, "bug.found")
    assert "test_n.py::test_n" in str(sighted.data) and "test_n.py::test_m" in str(sighted.data)
    cirun.deferred(repo, run=True)
    assert [b.id for b in _bugs(repo)] == ["BOLD"] and len(_events(repo, "bug.found")) == 2
