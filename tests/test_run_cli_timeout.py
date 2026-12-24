"""How the tests start the CLI: the ceiling of one call grows with the load of the machine
(Bfaef48ced6), and many setup calls can share one process."""

from __future__ import annotations

import subprocess

import _wait
import pytest
from _cli_helpers import run_cli_each
from conftest import RUN_CLI_TIMEOUT_MAX_S, RUN_CLI_TIMEOUT_S, run_cli


def _capture(monkeypatch) -> dict:
    seen: dict = {}

    def fake(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, "out", "err")

    monkeypatch.setattr(subprocess, "run", fake)
    return seen


def test_a_quiet_machine_keeps_the_base_ceiling(monkeypatch, tmp_path):
    monkeypatch.setattr(_wait.os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    monkeypatch.delenv("DDFLOW_TEST_TIME_SCALE", raising=False)
    seen = _capture(monkeypatch)
    assert run_cli(tmp_path, "status") == (0, "out", "err")
    assert seen["timeout"] == RUN_CLI_TIMEOUT_S


def test_a_saturated_machine_gets_a_longer_ceiling(monkeypatch, tmp_path):
    """The slow path forced: the fixed 300 s ceiling (the old shape) fails this."""
    _wait.pretend_saturated(monkeypatch)
    seen = _capture(monkeypatch)
    run_cli(tmp_path, "status")
    assert RUN_CLI_TIMEOUT_S * 3 <= seen["timeout"] <= RUN_CLI_TIMEOUT_MAX_S


def test_a_timed_out_call_names_the_command(monkeypatch, tmp_path):
    def hang(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"], output=b"partial out")

    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(
        AssertionError, match=r"`ddflow task add T1` did not finish within.*partial out"
    ):
        run_cli(tmp_path, "task", "add", "T1")


def test_many_calls_in_one_process_answer_as_a_process_each(repo):
    """In order, each with its own exit code and output, also after one that argparse ends."""
    calls = [
        ["init"],
        ["phase", "add", "P1", "--title", "one"],
        ["no-such-command"],
        ["show", "P1"],
    ]
    got = run_cli_each(repo, calls)
    assert [code for code, _out, _err in got] == [0, 0, 2, 0]
    assert "no-such-command" in got[2][2] and got[2][1] == ""
    assert got[3] == run_cli(repo, "show", "P1")


def test_a_process_that_dies_is_not_an_empty_answer(repo, monkeypatch):
    dead = subprocess.CompletedProcess([], 1, "", "Traceback: boom")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: dead)
    with pytest.raises(AssertionError, match=r"init; show P1: exit 1: Traceback: boom"):
        run_cli_each(repo, [["init"], ["show", "P1"]])
