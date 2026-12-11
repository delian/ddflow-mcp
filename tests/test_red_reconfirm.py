"""A red that rests on one failed post-merge check is re-run before it blocks a merge
(MR-red-confirm-before-enforce): a pass clears it with the evidence recorded, a repeat failure
confirms it, the tries are counted per failing commit and never by the clock.

Real git and event log in a temporary repository; the CI command itself is a stub.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git as _git
from helpers import state as _state

from ddflow.api import ci as CA
from ddflow.api import main_reconfirm as RC
from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services import mainwatch as MW

LM = importlib.import_module("ddflow.api.lifecycle.merge_mainred")


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", name)
    return _git(repo, "rev-parse", "HEAD")


class Stub:
    """A CI command that answers from ``self.ok`` and remembers what it was asked."""

    def __init__(self, ok: bool = False) -> None:
        self.ok = ok
        self.calls: list[tuple[str, str]] = []

    def run(self, *_a, ref: str, base: str = "", **_kw) -> CI.Result:
        self.calls.append((ref, base))
        sha = ref
        if self.ok:
            return CI.Result("passed", [CI.Check("command", True)], sha=sha)
        return CI.Result("failed", [CI.Check("command", False, "boom")], sha=sha)


@pytest.fixture
def red(repo: Path, monkeypatch) -> tuple[Path, str, Stub]:
    """A project whose head failed its post-merge check once; later commits moved main on."""
    run_cli(repo, "init")
    stub = Stub(ok=False)
    monkeypatch.setattr(CI, "main_command", lambda *_: ("fake check", ""))
    monkeypatch.setattr(CI, "run", stub.run)
    failed_at = _commit(repo, "a")
    CA.check_after_merge(repo, sha=failed_at, item="T1")
    _commit(repo, "b")  # main has moved on since the failure
    stub.calls.clear()
    return repo, failed_at, stub


def _is_red(repo: Path) -> bool:
    cfg = Config.load(repo)
    return MW.current(repo, cfg, _state(repo), branch="main", live_remote=False).red


def test_a_red_that_does_not_reproduce_is_cleared_and_says_why(red) -> None:
    repo, failed_at, stub = red
    assert _is_red(repo)
    stub.ok = True
    got = RC.reconfirm(repo, branch="main")
    assert got["status"] == RC.CLEARED and got["sha"] == failed_at and got["tries"] == 1
    assert "not reproduced" in got["why"]
    assert stub.calls == [(failed_at, failed_at)]  # exactly that commit, not the moved target
    rec = [r for r in _state(repo).ci_results if r["stage"] == "merge"][-1]
    assert rec["ok"] and rec["scope"] == "reconfirm" and rec["sha"] == failed_at
    assert not _is_red(repo)


def test_a_red_that_reproduces_stays_red_and_is_not_re_run_past_the_limit(red) -> None:
    repo, _failed_at, stub = red
    got = RC.reconfirm(repo, branch="main")
    assert got["status"] == RC.CONFIRMED and got["tries"] == 1
    assert _is_red(repo)
    again = RC.reconfirm(repo, branch="main")
    assert again["status"] == RC.CONFIRMED and again["tries"] == 1
    assert len(stub.calls) == 1  # bounded by [merge].red_reconfirm_tries, a count


def test_the_tries_are_a_knob_and_zero_turns_it_off(red) -> None:
    repo, _sha, stub = red
    run_cli(repo, "config", "merge.red_reconfirm_tries", "0")
    assert RC.reconfirm(repo, branch="main") == {}
    assert stub.calls == [] and _is_red(repo)
    run_cli(repo, "config", "merge.red_reconfirm_tries", "2")
    assert RC.reconfirm(repo, branch="main")["tries"] == 1
    assert RC.reconfirm(repo, branch="main")["tries"] == 2
    assert RC.reconfirm(repo, branch="main")["tries"] == 2
    assert len(stub.calls) == 2


def test_a_run_that_could_not_happen_clears_nothing_and_is_not_a_confirmation(
    red, monkeypatch
) -> None:
    repo, failed_at, stub = red
    asked: list[str] = []

    def cannot(*_a, ref: str, **_k) -> CI.Result:
        asked.append(ref)
        return CI.Result("unavailable", reason="no tool")  # a result that names no commit

    monkeypatch.setattr(CI, "run", cannot)
    got = RC.reconfirm(repo, branch="main")
    assert got["status"] == RC.UNAVAILABLE and "no tool" in got["why"] and got["tries"] == 0
    assert got["could_not"] == 1
    assert _is_red(repo)
    # its own bound: the second attempt is not run, and says the red stands unverified
    again = RC.reconfirm(repo, branch="main")
    assert again["status"] == RC.UNAVAILABLE and "unverified" in again["why"]
    assert asked == [failed_at]  # the bound held: one attempt, not one per merge
    # the real tries were not spent: once the host can run it, it is re-run and clears
    stub.ok = True
    monkeypatch.setattr(CI, "run", stub.run)
    run_cli(repo, "config", "merge.red_reconfirm_tries", "2")
    assert RC.reconfirm(repo, branch="main")["status"] == RC.CLEARED


def test_two_racing_merges_run_the_confirming_check_exactly_once(red, monkeypatch) -> None:
    """The second merge arrives while the first re-run is still running: it must not run a
    second one (the 2x-the-knob behaviour this replaces would run both)."""
    import threading

    repo, _failed_at, stub = red
    started, release = threading.Event(), threading.Event()
    real = stub.run

    def slow(*a, **k):
        started.set()
        assert release.wait(30)
        return real(*a, **k)

    monkeypatch.setattr(CI, "run", slow)
    first: dict = {}
    t = threading.Thread(target=lambda: first.update(RC.reconfirm(repo, branch="main")))
    t.start()
    assert started.wait(30)
    second = RC.reconfirm(repo, branch="main")  # the first is mid-run
    release.set()
    t.join(30)
    assert second["status"] == RC.SKIPPED and "running" in second["why"]
    assert first["status"] == RC.CONFIRMED and first["tries"] == 1
    assert len(stub.calls) == 1


def test_a_run_that_dies_before_it_finishes_keeps_its_claim(red) -> None:
    repo, failed_at, stub = red
    nonce, *_ = RC._claim(repo, "", failed_at, 1)  # claimed, never released
    assert nonce
    got = RC.reconfirm(repo, branch="main")
    assert got["status"] == RC.SKIPPED and stub.calls == []


def test_a_claim_that_never_finishes_is_written_off_after_later_claims_waited(red) -> None:
    repo, failed_at, stub = red
    assert RC._claim(repo, "", failed_at, 1)[0]  # claimed, its process died
    seen = [RC.reconfirm(repo, branch="main")["status"] for _ in range(3)]
    assert seen == [RC.SKIPPED] * 3 and stub.calls == []  # 2 * 1 + 1 waits are owed first
    got = RC.reconfirm(repo, branch="main")  # the 4th writes it off and runs
    assert got["status"] == RC.CONFIRMED and len(stub.calls) == 1
    assert got["could_not"] == 0


def test_waits_age_only_the_claim_they_waited_on(red) -> None:
    repo, failed_at, stub = red
    assert RC._claim(repo, "", failed_at, 1)[0]  # claim A, never released
    for _ in range(3):
        assert RC.reconfirm(repo, branch="main")["status"] == RC.SKIPPED  # 3 waits on A
    assert RC._claim(repo, "", failed_at, 1)[0]  # the next claim writes A off and holds B
    # B is live; the three waits belong to A and must not age B
    got = RC.reconfirm(repo, branch="main")
    assert got["status"] == RC.SKIPPED and got["tries"] == 0
    assert stub.calls == []


def test_a_merge_that_waited_while_another_cleared_the_red_enforces_nothing(red) -> None:
    repo, _failed_at, stub = red
    stub.ok = True
    assert RC.reconfirm(repo, branch="main")["status"] == RC.CLEARED
    assert RC.reconfirm(repo, branch="main") == {}  # nothing owed any more


def test_a_switched_off_post_merge_check_is_not_re_run(red) -> None:
    repo, _failed_at, stub = red
    run_cli(repo, "config", "ci.on_merge", "off")
    assert RC.reconfirm(repo, branch="main") == {}
    assert stub.calls == []


def test_a_main_that_is_not_red_re_runs_nothing(repo: Path, monkeypatch) -> None:
    run_cli(repo, "init")
    stub = Stub(ok=True)
    monkeypatch.setattr(CI, "main_command", lambda *_: ("fake check", ""))
    monkeypatch.setattr(CI, "run", stub.run)
    CA.check_after_merge(repo, sha=_commit(repo, "a"))
    stub.calls.clear()
    assert RC.reconfirm(repo, branch="main") == {}
    assert stub.calls == []


def test_the_merge_gate_re_reads_state_after_a_cleared_red(red) -> None:
    repo, _failed_at, stub = red
    stub.ok = True
    lines: list[str] = []
    cfg = Config.load(repo)
    again = LM._reconfirmed(repo, cfg, _state(repo), "", lines.append, branch="main", item="T2")
    assert again is not None and not MW.current(repo, again[1], again[2], branch="main").red
    assert any("not reproduced" in ln for ln in lines)
