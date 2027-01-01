"""`complete` repeated on a done item writes nothing and says so (B-complete-repeat-writes-again).

Ports and adapters: none new. Each test works in pytest's disposable repository.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.api.lifecycle.complete import finish
from ddflow.infra.log import EventLog


def _done(repo: Path) -> None:
    for step in (
        ["init"],
        ["task", "add", "T1", "--title", "work"],
        ["claim", "T1", "--no-worktree"],
    ):
        code, out, err = run_cli(repo, *step)
        assert code == 0, f"{step}: {out}{err}"
    code, out, err = run_cli(repo, "complete", "T1", "--force", "--model", "some-model")
    assert code == 0, out + err


def _completions(repo: Path) -> int:
    return sum(e.kind == "item.completed" and e.subject == "T1" for e in EventLog(repo).read_all())


@pytest.mark.parametrize("extra", [(), ("--force",), ("--sha", "HEAD")])
def test_a_repeat_writes_no_second_completion(repo, extra):
    _done(repo)
    code, out, err = run_cli(repo, "complete", "T1", "--model", "some-model", *extra)
    assert code == 2, out + err
    assert "already completed" in out + err, out + err
    assert _completions(repo) == 1


def test_two_calls_that_overlap_record_one_completion(repo):
    for step in (
        ["init"],
        ["task", "add", "T1", "--title", "work"],
        ["claim", "T1", "--no-worktree"],
    ):
        code, out, err = run_cli(repo, *step)
        assert code == 0, f"{step}: {out}{err}"
    said: list[tuple[int, str, str]] = []
    calls = [
        threading.Thread(
            target=lambda: said.append(
                run_cli(repo, "complete", "T1", "--force", "--model", "some-model")
            )
        )
        for _ in range(4)
    ]

    for t in calls:
        t.start()
    for t in calls:
        t.join()
    codes = sorted(code for code, _out, _err in said)
    assert _completions(repo) == 1, said
    assert codes == [0, 2, 2, 2], said
    assert "(None)" not in str(said), said


def test_a_repeat_releases_the_lease_a_cut_off_completion_left(repo):
    for step in (
        ["init"],
        ["task", "add", "T1", "--title", "work"],
        ["claim", "T1", "--no-worktree"],
    ):
        code, out, err = run_cli(repo, *step)
        assert code == 0, f"{step}: {out}{err}"
    # the first completion was cut off after its record: the lease is still there
    EventLog(repo, "tester").append("item.completed", "T1", {"sha": "", "kind": "task"})
    code, out, err = run_cli(repo, "complete", "T1", "--model", "some-model")
    assert code == 2, out + err
    assert any(e.kind == "lease.released" and e.subject == "T1" for e in EventLog(repo).read_all())


def test_a_repeat_of_a_finished_completion_adds_nothing_to_the_log(repo):
    _done(repo)
    before = [e.kind for e in EventLog(repo).read_all()]
    for _ in range(2):
        assert run_cli(repo, "complete", "T1", "--model", "some-model")[0] == 2
    assert [e.kind for e in EventLog(repo).read_all()] == before


def test_the_caller_that_waited_reports_the_completion_recorded_meanwhile(repo, monkeypatch):
    for step in (
        ["init"],
        ["task", "add", "T1", "--title", "work"],
        ["claim", "T1", "--no-worktree"],
    ):
        code, out, err = run_cli(repo, *step)
        assert code == 0, f"{step}: {out}{err}"
    real = finish._record_lock

    @contextmanager
    def another_finished_first(root, item):
        with real(root, item):
            EventLog(repo, "other").append("item.completed", item, {"sha": "", "kind": "task"})
            yield

    monkeypatch.setattr(finish, "_record_lock", another_finished_first)
    out = finish.complete(repo, "T1", force=True, model="some-model")
    assert out.exit == 2 and "already completed (" in out.reason, out.reason
    assert "(None)" not in out.reason and _completions(repo) == 1, out.reason
