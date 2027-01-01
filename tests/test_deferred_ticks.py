"""The deferred whole-suite run starts from the lazy tick of merge and complete, not only from
the merge that asks for it (B-deferred-run-known-limits), and never from a read's (Q57a9ffb8ff)."""

from __future__ import annotations

import subprocess

import pytest
from conftest import run_cli

from ddflow.api import schedule_tick as ST
from ddflow.services import deferred as D
from ddflow.services import jobs
from ddflow.services.ci import deferred_run as DR


def _suite_repo(repo) -> None:
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        '[gate.unit_tests]\ncommand = "sh suite.sh"\n\n'
        '[test_runner]\nkind = "custom"\nmatch = \'suite\\.sh\'\nresult_format = "tap"\n\n'
        '[ci]\nfull_suite_interval_s = 60\n\n[scheduler]\ntick = "lazy"\ntick_min_interval_s = 0\n',
        "utf-8",
    )
    (repo / "suite.sh").write_text("echo 'ok 1 - a'\n", "utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "suite"], check=True)
    DR.mark_home(repo)  # as a merge made here does


@pytest.fixture
def launched(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(
        jobs, "launch", lambda command, cwd, log, plan=None: seen.append(command) or 1
    )
    return seen


def test_the_lazy_tick_of_a_completion_starts_a_due_deferred_run(repo, launched):
    _suite_repo(repo)
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1.0))
    ST.lazy(repo, via="complete")
    assert len(launched) == 1 and "ci deferred --run" in launched[0]


@pytest.mark.parametrize("via", ["brief", "session_start", "complete", "merge"])
def test_only_what_changed_main_starts_a_due_run(repo, launched, via):
    _suite_repo(repo)
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1.0))
    ST.lazy(repo, via=via)
    assert len(launched) == (via in ("complete", "merge"))


def test_the_lazy_tick_is_quiet_when_nothing_awaits_a_run(repo, launched):
    _suite_repo(repo)
    ST.lazy(repo, via="merge")
    assert launched == []


def test_a_second_tick_while_the_run_is_alive_starts_nothing(repo, launched, monkeypatch):
    from ddflow.adapters.proc import current_pid

    _suite_repo(repo)
    monkeypatch.setattr(
        jobs,
        "launch",
        lambda command, cwd, log, plan=None: launched.append(command) or current_pid(),
    )
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1.0))
    ST.lazy(repo, via="merge")
    ST.lazy(repo, via="complete")
    assert len(launched) == 1


def test_the_stage_is_registered_beside_the_triggers_stage():
    from ddflow.services import schedule_tick as S

    names = list(S.STAGES)
    assert "deferred" in names and "triggers" in names
