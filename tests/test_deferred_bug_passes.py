"""A bug the deferred whole-suite run filed ends when later runs pass its tests (Bab89950626).

Nothing closed such a bug: 42 were open while their tests passed. One pass is no proof either
(B-invalid-on-one-pass-flaky), so the closure needs repeated runs, names both commits and the
runs, claims no fix, and is undone by the next failure. The suite here is a shell script that
prints TAP: nothing is Python.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys

import pytest
from conftest import run_cli

from ddflow.api import cirun
from ddflow.api import knowledge as K
from ddflow.api._base import _load
from ddflow.api.bug_reopen import bug_reopen
from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.services import deferred as D


def _git(repo, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _run(repo, *lines: str, knob: str = ""):
    """Commit a suite printing ``lines`` (red when one is `not ok`) and run it as the deferred
    run of a fresh merge; the outcome and the commit tested."""
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[gate.unit_tests]\ncommand = "sh suite.sh"\n\n'
        '[test_runner]\nkind = "custom"\nmatch = "suite.sh"\nresult_format = "tap"\n'
        'narrow_command = "{command} {ids}"\nunlimited_failures = "--all"\n\n'
        "[ci]\nfull_suite_interval_s = 60\n" + knob,
        "utf-8",
    )
    red = any(ln.startswith("not ok") for ln in lines)
    body = "".join(f"echo '{ln}'\n" for ln in lines) + f"exit {int(red)}\n"
    (repo / "suite.sh").write_text(body, "utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "suite", "--allow-empty")
    sha = _git(repo, "rev-parse", "HEAD")
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(D.Request("T1", sha, 1.0))
    return cirun.deferred(repo, run=True), sha


RED = ("not ok 1 - broken", "ok 2 - fine")
GREEN = ("ok 1 - broken", "ok 2 - fine")


def _state(repo):
    return _load(repo, "")[2]


def _bug(repo):
    (bug,) = _state(repo).bugs.values()
    return bug


def _closures(repo):
    return [e for e in _load(repo, "")[0].read_all() if e.kind == "bug.stopped_failing"]


def test_repeated_passes_close_the_bug_naming_both_commits_and_the_runs(repo):
    _, failed_at = _run(repo, *RED)
    task = _bug(repo).fix_task
    for _ in range(2):
        out, _sha = _run(repo, *GREEN)
        assert _bug(repo).open and out.data["closed"] == []
    out, passed_at = _run(repo, *GREEN)

    bug = _bug(repo)
    assert bug.resolution == "stopped_failing" and not bug.fixed_at and not bug.invalid_at
    assert (bug.failed_sha, bug.passed_sha) == (failed_at, passed_at)
    assert len({r["run"] for r in bug.passes}) == 3
    assert out.data["closed"] == [bug.id]
    assert _state(repo).items[task].removed
    (event,) = _closures(repo)
    assert event.data["failed_sha"] == failed_at and event.data["passed_sha"] == passed_at
    assert len(event.data["runs"]) == 3


def test_a_red_run_credits_the_files_that_passed_in_it(repo):
    _run(repo, *RED)
    old = _bug(repo).id
    _run(repo, "ok 1 - broken", "not ok 2 - fine")
    held = _state(repo).bugs[old]
    assert held.open and len(held.passes) == 1


def test_a_pytest_suite_is_read_through_the_report_it_is_asked_for(repo):
    """The whole way with pytest, whose -q output names no passed test: red, then green once."""
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        f'[gate.unit_tests]\ncommand = "{sys.executable} -m pytest -q -p no:cacheprovider"\n\n'
        "[ci]\nfull_suite_interval_s = 60\n",
        "utf-8",
    )
    # Its own root for pytest: in ci the temp folder lies in this repository, whose configuration
    # would otherwise name the report's tests from here (B8450be620a).
    (repo / "pytest.ini").write_text("[pytest]\n", "utf-8")
    (repo / "test_other.py").write_text("def test_fine():\n    pass\n", "utf-8")

    def run(body: str):
        (repo / "test_a.py").write_text(body, "utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "suite")
        sha = _git(repo, "rev-parse", "HEAD")
        D.Store(repo / ".ddflow" / "local" / "deferred.json").add(D.Request("T1", sha, 1.0))
        return cirun.deferred(repo, run=True)

    run("def test_x():\n    assert 0\n")
    assert _bug(repo).test_ids == ["test_a.py::test_x"]
    out = run("def test_x():\n    pass\n")
    assert out.data["uncredited"] == {} and len(_bug(repo).passes) == 1
    out = run("def test_renamed():\n    pass\n")
    assert "not run" in out.data["uncredited"][_bug(repo).id] and len(_bug(repo).passes) == 1


@pytest.mark.parametrize("line", ["ok 1 - broken # SKIP no shell", "ok 7 - another"])
def test_a_skipped_or_missing_test_is_no_pass(repo, line):
    _run(repo, *RED)
    for _ in range(4):
        out, _ = _run(repo, line, "ok 2 - fine")
    bug = _bug(repo)
    assert bug.open and bug.passes == []
    assert bug.id in out.data["uncredited"]


def test_a_bug_that_fails_again_after_a_pass_is_flaky_and_stays_open(repo):
    _run(repo, *RED)
    _run(repo, *GREEN)
    _run(repo, *RED)
    for _ in range(5):
        _run(repo, *GREEN)
    bug = _bug(repo)
    assert bug.open and bug.flaky and not _closures(repo)
    refused = K.bug_stopped_failing(repo, bug.id)
    assert refused.exit == 3 and "flaky" in refused.reason
    assert "flaky" in run_cli(repo, "show", bug.id)[1]


def test_a_pass_on_the_very_commit_that_failed_is_flaky_not_progress(repo):
    _, sha = _run(repo, *RED)
    held = _bug(repo)
    passed = {"sha": sha[:12], "run": "r1", **held.failure}
    _load(repo, "")[0].append("bug.run_passed", held.id, passed)
    assert _bug(repo).flaky and _bug(repo).open


def test_a_later_failure_reopens_the_same_bug_with_a_task(repo):
    _run(repo, *RED)
    first = _bug(repo).id
    for _ in range(3):
        _run(repo, *GREEN)
    assert not _bug(repo).open
    out, _ = _run(repo, *RED)

    bug = _bug(repo)  # one bug still
    assert bug.id == first and bug.open and bug.flaky and bug.sightings >= 2
    assert out.data["bugs"] == [] and out.data["sighted"] == [first]
    assert out.data["reopened"] == [first]
    task = _state(repo).items[bug.fix_task]
    assert not task.removed and not task.terminal


def test_a_file_whose_bug_was_closed_as_false_is_still_a_new_bug(repo):
    _run(repo, *RED)
    _load(repo, "")[0].append("bug.invalid", _bug(repo).id, {"reason": "closed for the test"})
    _run(repo, *RED)
    assert len(_state(repo).bugs) == 2


def test_the_number_of_runs_is_a_knob_and_zero_never_closes(repo):
    _run(repo, *RED)
    for _ in range(4):
        _run(repo, *GREEN, knob="\n[bugs]\nclose_after_passes = 0\n")
    assert _bug(repo).open
    _run(repo, *GREEN, knob="\n[bugs]\nclose_after_passes = 2\n")
    assert not _bug(repo).open


def test_the_knob_defaults_to_three_and_refuses_one(repo):
    assert _load(repo, "")[1].bugs.close_after_passes == 3
    code, _out, err = run_cli(repo, "config", "--set", "bugs.close_after_passes", "1")
    assert code != 0 and "close_after_passes" in err


def test_the_verb_refuses_without_the_recorded_evidence(repo):
    _run(repo, *RED)
    bug = _bug(repo).id
    _run(repo, *GREEN)
    out = K.bug_stopped_failing(repo, bug)
    assert out.exit == 3 and "1 of 3" in out.reason and _bug(repo).open

    hand = K.bug_found(repo, summary="something a person saw by hand", no_task=True).data["id"]
    out = K.bug_stopped_failing(repo, hand)
    assert out.exit == 3 and "commit" in out.reason
    assert K.bug_stopped_failing(repo, "Bnope").exit == 3


def test_the_verb_closes_what_the_knob_left_open_and_lists_the_rest(repo):
    _run(repo, *RED)
    bug = _bug(repo).id
    for _ in range(3):
        _run(repo, *GREEN, knob="\n[bugs]\nclose_after_passes = 0\n")
    code, text, _ = run_cli(repo, "bug", "stopped-failing")
    assert code == 0 and bug in text and "3 of 3" in text
    code, text, err = run_cli(repo, "bug", "stopped-failing", bug)
    assert code == 0, err
    assert "no fix identified" in text
    assert _bug(repo).resolution == "stopped_failing"
    assert "stopped failing" in run_cli(repo, "show", bug)[1]
    assert K.bug_stopped_failing(repo, bug).exit == 3  # closed already


def test_a_fix_task_somebody_holds_keeps_the_bug_open(repo):
    _run(repo, *RED)
    task = _bug(repo).fix_task
    held = {"holder": "other", "ttl_s": 10**9, "at": 4e9, "globs": []}
    _load(repo, "other")[0].append("lease.acquired", task, held)
    for _ in range(4):
        out, _ = _run(repo, *GREEN)
    assert _bug(repo).open and out.data["closed"] == []
    assert task in out.data["held"][_bug(repo).id]


def test_the_run_never_drops_the_task_its_own_agent_works_on(repo):
    _run(repo, *RED)
    task = _bug(repo).fix_task
    log = _load(repo, "")[0]
    held = {"holder": log.agent_id, "ttl_s": 10**9, "at": 4e9, "globs": []}
    log.append("lease.acquired", task, held)
    for _ in range(3):
        _run(repo, *GREEN)
    assert _bug(repo).open and not _state(repo).items[task].terminal
    out = K.bug_stopped_failing(repo, _bug(repo).id)  # its holder may decide so itself
    assert out.exit == 0 and _bug(repo).resolution == "stopped_failing"


def test_a_hand_reopened_bug_counts_its_passes_from_zero(repo):
    _run(repo, *RED)
    for _ in range(3):
        _run(repo, *GREEN)
    bug = _bug(repo).id
    assert bug_reopen(repo, bug, reason="seen again by hand").exit == 0
    K.bug_file_tasks(repo, bug_id=bug)
    _run(repo, *GREEN)
    assert _bug(repo).open and len(_bug(repo).passes) == 1


def _ev(n: int, kind: str, data: dict) -> Event:
    return Event(
        kind=kind,
        subject="B1",
        ts=f"2026-01-01T00:00:0{n}Z",
        agent="a",
        lamport=n,
        id=f"e{n}",
        data=data,
    )


def test_old_logs_replay_and_a_closure_without_evidence_closes_nothing():
    old = [_ev(1, "bug.found", {"summary": "s"})]
    bug = fold(old).bugs["B1"]
    assert bug.open and bug.passes == [] and not bug.flaky
    bare = fold([*old, _ev(2, "bug.stopped_failing", {"failed_sha": "a" * 40})]).bugs["B1"]
    assert bare.open
    # the same run delivered twice is one run
    passed = {"sha": "b" * 40, "run": "r1"}
    twice = [*old, _ev(2, "bug.run_passed", passed), _ev(3, "bug.run_passed", passed)]
    assert len(fold(twice).bugs["B1"].passes) == 1


def test_a_failure_another_clone_recorded_undoes_or_prevents_the_closure():
    a, b = "a" * 40, "b" * 40
    found = _ev(1, "bug.found", {"summary": "s", "suite_run": {"sha": a, "run": "r0"}})
    answers = {"failed_sha": a, "failed_run": "r0"}
    passed = _ev(2, "bug.run_passed", {"sha": b, "run": "r1", **answers})
    closed = {
        "failed_sha": a,
        "failed_run": "r0",
        "passed_sha": b,
        "runs": [{"sha": b, "run": "r1"}],
    }
    again = {"suite_run": {"sha": b, "run": "r2"}}
    late = [found, passed, _ev(3, "bug.stopped_failing", closed), _ev(4, "bug.found", again)]
    early = [found, passed, _ev(3, "bug.found", again), _ev(4, "bug.stopped_failing", closed)]
    for events in (late, early):
        bug = fold(events).bugs["B1"]
        assert bug.open and bug.flaky
    assert fold(late[:3]).bugs["B1"].resolution == "stopped_failing"
    same = _ev(2, "bug.stopped_failing", {**closed, "passed_sha": a})
    assert fold([found, same]).bugs["B1"].open


def test_a_failure_recorded_while_the_run_was_going_is_not_answered_by_its_pass(repo, monkeypatch):
    _run(repo, *RED)
    keep = cirun.SuiteRun.keep

    def meanwhile(self, *args):
        keep(self, *args)
        _load(repo, "")[0].append(
            "bug.found", _bug(repo).id, {"suite_run": {"sha": "d" * 40, "run": "other"}}
        )

    monkeypatch.setattr(cirun.SuiteRun, "keep", meanwhile)
    out, _ = _run(repo, *GREEN)
    assert _bug(repo).passes == [] and "during the run" in out.data["uncredited"][_bug(repo).id]


def test_a_pass_from_a_clone_that_had_not_seen_the_last_failure_is_no_answer_to_it():
    first, second = {"sha": "a" * 40, "run": "r0"}, {"sha": "c" * 40, "run": "r9"}

    def passes(failure: dict, *at: int) -> list[Event]:
        answers = {"failed_sha": failure["sha"], "failed_run": failure["run"]}
        return [_ev(n, "bug.run_passed", {"sha": "b" * 40, "run": f"p{n}", **answers}) for n in at]

    found = [_ev(1, "bug.found", {"suite_run": first}), _ev(2, "bug.found", {"suite_run": second})]
    assert fold([*found, *passes(first, 3, 4, 5)]).bugs["B1"].passes == []
    assert len(fold([*found, *passes(second, 3, 4, 5)]).bugs["B1"].passes) == 3
    # nor does that clone's closure, which rests on them
    runs = [{"sha": "b" * 40, "run": "p3"}]
    closed = {"failed_sha": "a" * 40, "failed_run": "r0", "passed_sha": "b" * 40, "runs": runs}
    bug = fold([*found, *passes(first, 3), _ev(4, "bug.stopped_failing", closed)]).bugs["B1"]
    assert bug.open and bug.failed_run == "r9"


def test_a_bug_another_clones_failure_reopened_gets_a_live_task_even_on_a_green_run(repo):
    _run(repo, *RED)
    for _ in range(3):
        _run(repo, *GREEN)
    bug = _bug(repo)
    assert not bug.open
    foreign = {"suite_run": {"sha": "d" * 40, "run": "clone"}}
    _load(repo, "")[0].append("bug.found", bug.id, foreign)
    assert _bug(repo).open and _bug(repo).fix_task == ""
    _run(repo, *GREEN)
    task = _state(repo).items[_bug(repo).fix_task]
    assert not task.removed and not task.terminal and _bug(repo).open


def test_a_pass_on_the_failing_commit_leaves_the_bug_open_wherever_it_is_sorted():
    failed = {"failed_sha": "a" * 40, "failed_run": "r0"}
    found = {"suite_run": {"sha": "a" * 40, "run": "r0"}, "fix_task": "fix-B1"}
    same = {"sha": "a" * 40, "run": "p0", **failed}
    runs = [{"sha": "b" * 40, "run": "p1"}]
    closed = {**failed, "passed_sha": "b" * 40, "runs": runs}
    after = [_ev(2, "bug.stopped_failing", closed), _ev(3, "bug.run_passed", same)]
    before = [_ev(2, "bug.run_passed", same), _ev(3, "bug.stopped_failing", closed)]
    for events in (after, before):
        bug = fold([_ev(1, "bug.found", found), *events]).bugs["B1"]
        assert bug.open and bug.flaky


def test_evidence_from_before_a_reopen_supports_nothing_after_it():
    failed = {"failed_sha": "a" * 40, "failed_run": "r0"}
    found = _ev(1, "bug.found", {"suite_run": {"sha": "a" * 40, "run": "r0"}})
    old = {"sha": "b" * 40, "run": "p1", **failed}
    runs = [{"sha": "b" * 40, "run": "p1"}]
    closed = {**failed, "passed_sha": "b" * 40, "runs": runs}
    reopened = _ev(4, "bug.reopened", {"reason": "seen again by hand"})
    late = [_ev(5, "bug.run_passed", old), _ev(6, "bug.stopped_failing", closed)]
    early = [_ev(2, "bug.run_passed", old), _ev(3, "bug.stopped_failing", closed)]
    for events in ([found, reopened, *late], [found, *early, reopened]):
        bug = fold(events).bugs["B1"]
        assert bug.open and bug.passes == []
    new = _ev(7, "bug.run_passed", {**old, "run": "p2", "reopened_at": reopened.ts})
    assert len(fold([found, *early, reopened, new]).bugs["B1"].passes) == 1


def test_the_same_failing_run_told_twice_is_one_failure():
    red = _ev(1, "bug.found", {"summary": "s", "suite_run": {"sha": "a" * 40, "run": "r0"}})
    answers = {"failed_sha": "a" * 40, "failed_run": "r0"}
    green = _ev(2, "bug.run_passed", {"sha": "b" * 40, "run": "r1", **answers})
    bug = fold([red, green, _ev(3, "bug.found", red.data)]).bugs["B1"]
    assert len(bug.passes) == 1 and not bug.flaky


def test_a_bug_without_recorded_ids_waits_for_those_its_summary_lists():
    from ddflow.services.ci import bug_passes as BP

    title = f"{D.BUG_TITLE}t/a.py fails (2 test(s)); suspects: x"
    listed = {"title": title, "summary": f"{title}. Failing ids: t/a.py::x, t/a.py::y"}
    assert BP.tests_of(fold([_ev(1, "bug.found", listed)]).bugs["B1"]) == ["t/a.py::x", "t/a.py::y"]
    bare = fold([_ev(1, "bug.found", {"title": title, "summary": "s"})]).bugs["B1"]
    assert BP.tests_of(bare) == ["t/a.py"]


def test_a_reopened_bug_left_without_a_task_gets_one_at_the_next_failure(repo):
    _run(repo, *RED)
    bug = _bug(repo)
    log = _load(repo, "")[0]  # a run that died between the reopen and the filing of the task
    log.append("task.removed", bug.fix_task, {"reason": "closed"})
    log.append("bug.reopened", bug.id, {"reason": "x", "fix_task": ""})
    _run(repo, *RED)
    task = _state(repo).items[_bug(repo).fix_task]
    assert not task.removed and not task.terminal


def test_a_bug_filed_before_the_commit_was_a_field_reads_it_from_its_evidence():
    from ddflow.services.ci import bug_passes as BP

    said = "deferred whole-suite run (CI-main-deferred-full) on c6b0ff8155a3; full output: x"
    named = {"title": f"{D.BUG_TITLE}t.sh fails (1 test(s)); suspects: x", "summary": "s"}
    old = fold([_ev(1, "bug.found", {**named, "found_evidence": said})]).bugs["B1"]
    assert old.failed_sha == "c6b0ff8155a3"
    # and with no commit on record nothing can be claimed
    bare = fold([_ev(1, "bug.found", named)]).bugs["B1"]
    bare.passes = [{"sha": "b" * 40, "run": f"r{n}"} for n in range(5)]
    assert not BP.standing(bare, 3).ready and "commit" in BP.standing(bare, 3).why


def test_no_reader_counts_it_open_fixed_or_invalid(repo):
    from ddflow.core.progress.totals import queue_totals

    _run(repo, *RED)
    for _ in range(3):
        _run(repo, *GREEN)
    counts = queue_totals(_state(repo)).bugs
    assert counts["open"] == counts["fixed"] == counts["invalid"] == 0
    assert counts["stopped_failing"] == counts["total"] == 1
    assert "[stopped failing]" in run_cli(repo, "recall", "deferred full run broken")[1]


@pytest.mark.parametrize("extra", ["", ", stopped_at text"])
def test_shell_completion_names_a_bugs_state_as_the_record_does(tmp_path, extra):
    from ddflow.services import completion_ids as CI

    index = tmp_path / "index.db-0123456789abcdef"
    with sqlite3.connect(index) as con:
        con.execute("create table meta(k text, v text)")
        con.execute("insert into meta values('schema', '12')")
        con.execute(f"create table bugs(id text, fixed_at text, invalid_at text{extra})")
        con.execute("insert into bugs(id, fixed_at, invalid_at) values('B1', 't', 't')")
        con.commit()
        assert CI.states(index=str(index)) == ["fixed"]  # a fix wins, as in Bug.resolution
        con.execute("update bugs set fixed_at = '', invalid_at = ''")  # how an open one is stored
        con.commit()
        assert CI.states(index=str(index)) == ["open"]


def test_it_is_served_over_mcp():
    from ddflow.surfaces.tools import TOOLS
    from ddflow.surfaces.tools.families import FAMILIES

    assert "stopped_failing" in FAMILIES["ddflow_bug"].actions()
    assert "ddflow_bug_stopped_failing" in TOOLS
