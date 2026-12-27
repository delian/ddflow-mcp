"""A started gate run always ends in a recorded outcome (B58842554a7).

`gate run unit_tests` moved to the background by a harness vanished with no output and no
record; `gate status` still showed the gate unrecorded. A SIGKILL cannot be caught, so the
run leaves a started-marker that the next gate call sweeps into `unavailable`; a SIGTERM
(the usual timeout) is caught and recorded by the dying run itself.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import marked_ancestors_seam as seam
from conftest import run_cli
from helpers import git as _git
from whole_suite_asked import whole_suite_asked  # noqa: F401 -- autouse, by import

from ddflow.config import Config
from ddflow.core.model import Item
from ddflow.infra.log import EventLog
from ddflow.services import ci as CI
from ddflow.services import gates as G
from ddflow.services import suitelock as SL

OK = 0
pytestmark = pytest.mark.skipif(os.name != "posix", reason="signals are POSIX")


def _setup(repo: Path, tmp_path: Path) -> tuple[Path, Path]:
    began = tmp_path / "began"
    cmd = (
        f"{sys.executable} -c \"import pathlib,time; pathlib.Path({str(began)!r}).write_text('x'); "
        'time.sleep(120)"'
    )
    run_cli(repo, "init")
    assert run_cli(repo, "config", "--set", "gate.unit_tests.command", cmd)[0] == OK
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    tree = repo.parent / "agent-tree"
    _git(repo, "worktree", "add", "-q", str(tree), "-b", "agent-work")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    assert run_cli(tree, "claim", "T1", "--no-worktree")[0] == OK
    return tree, began


def _start(repo: Path, began: Path) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": seam.pythonpath(str(Path(__file__).resolve().parents[1]))}
    p = subprocess.Popen(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), "gate", "run", "T1", "unit_tests"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    deadline = time.monotonic() + 120
    while not began.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert began.exists(), "the gate command never started"
    return p


def _gate(repo: Path) -> dict:
    _code, out, _err = run_cli(repo, "--json", "show", "T1")
    return json.loads(out)["gates"].get("unit_tests", {})


def test_a_sigkilled_run_is_recorded_unavailable_by_the_next_call(repo, tmp_path):
    repo, began = _setup(repo, tmp_path)
    p = _start(repo, began)
    os.killpg(p.pid, signal.SIGKILL)  # the process and the command it was running
    p.communicate(timeout=30)
    code, out, err = run_cli(repo, "gate", "status", "T1")
    assert code == OK, out + err
    gate = _gate(repo)
    assert gate.get("outcome") == "unavailable", gate
    assert "killed" in gate["reason"], gate


def test_a_sigterm_run_records_unavailable_before_it_exits(repo, tmp_path):
    repo, began = _setup(repo, tmp_path)
    p = _start(repo, began)
    p.send_signal(signal.SIGTERM)
    p.communicate(timeout=60)
    gate = _gate(repo)
    assert gate.get("outcome") == "unavailable", gate
    assert "SIGTERM" in gate["reason"], gate
    assert not list(tmp_path.rglob("*.running.*.json"))


def test_a_live_gate_run_pid_is_named_by_the_running_registry(tmp_path):
    """A kill-guard asks the running registry whether a pid is a live gate run, so a kilo
    lane's kill command can refuse it (Bdc36133113). The registry, not a process
    environment, is the truth: `/proc/<pid>/environ` never shows a later `os.environ` edit."""
    from ddflow.services.gates import running as R

    m = R.mark_started(tmp_path, "T1", "unit_tests")
    assert m is not None, "the marker write failed"
    try:
        found = R.gate_run_for_pid(tmp_path, os.getpid())
        assert found is not None and (found.item, found.gate) == ("T1", "unit_tests")
        assert R.gate_run_for_pid(tmp_path, os.getpid() + 1_000_000) is None
    finally:
        R.clear_started(m)
    assert R.gate_run_for_pid(tmp_path, os.getpid()) is None, "a cleared marker still guards"


def test_a_dead_marker_for_a_gate_that_is_gone_is_dropped_without_a_record(repo, tmp_path):
    tree, _began = _setup(repo, tmp_path)  # `repo` stays the primary
    d = repo / ".ddflow" / "runs" / "T1"
    d.mkdir(parents=True, exist_ok=True)
    stale = d / "no_such_gate.running.1.json"
    stale.write_text(
        json.dumps(
            {
                "item": "T1",
                "gate": "no_such_gate",
                "pid": 2**22,
                "pid_start": "",
                "host": socket.gethostname(),
                "at": "2026-01-01T00:00:00.000000Z",
                "path": "",
            }
        )
    )
    assert run_cli(tree, "gate", "status", "T1")[0] == OK
    assert not stale.exists()


@pytest.mark.parametrize(
    ("in_gate", "expected"),
    [pytest.param("ci", 2, id="nested"), pytest.param("", 130, id="direct")],
)
def test_interrupting_a_queued_ci_reports_the_correct_exit(
    repo, tmp_path, monkeypatch, in_gate, expected
):
    assert run_cli(repo, "init")[0] == OK
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    pre_commit = fake_bin / "pre-commit"
    pre_commit.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    pre_commit.chmod(0o700)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("DDFLOW_CI_MAX_CONCURRENT_SUITES", "1")
    monkeypatch.setenv("DDFLOW_SUITES_MAX_CONCURRENT", "1")
    monkeypatch.setenv("DDFLOW_CI_SUITE_WAIT_S", "90")
    cfg = Config.load(repo)
    env = {
        **os.environ,
        "DDFLOW_CI_COMMAND": CI.DEFAULT_COMMAND,
        "DDFLOW_RUNNING_GATE": in_gate,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": seam.pythonpath(str(Path(__file__).resolve().parents[1])),
    }

    with (
        SL.hold(cfg, "fixture-blocker"),
        subprocess.Popen(
            [sys.executable, "-m", "ddflow", "--repo", str(repo), "ci", "run", "--full"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        ) as p,
    ):
        try:
            deadline = time.monotonic() + 60
            while p.poll() is None and not SL.running(cfg)[1] and time.monotonic() < deadline:
                time.sleep(0.05)
            assert SL.running(cfg)[1] == 1, "the nested CI never queued"
            p.send_signal(signal.SIGINT)
            out, err = p.communicate(timeout=30)
            assert SL.running(cfg)[1] == 0, "the interrupted CI kept its ticket"
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate(timeout=30)

    assert p.returncode == expected, (p.returncode, out, err)
    if in_gate:
        assert err.strip().splitlines()[-1] == "CI was interrupted before a verdict"
        assert (
            G.classify_exit(G.DEFAULT_GATES["ci"], p.returncode, out + err).outcome == "unavailable"
        )
    assert G.classify_exit(G.DEFAULT_GATES["ci"], 130, "").outcome == "failed"


def test_a_configured_ci_command_exiting_130_stays_a_failure(repo, tmp_path, monkeypatch):
    # Negative control: an arbitrary command that returns 130 itself proves no interruption.
    assert run_cli(repo, "init")[0] == OK
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    marker = tmp_path / "ran"
    env = {
        **os.environ,
        "DDFLOW_CI_COMMAND": f"sh -c 'touch {marker}; exit 130'",
        "DDFLOW_RUNNING_GATE": "ci",
        "PYTHONPATH": seam.pythonpath(str(Path(__file__).resolve().parents[1])),
    }
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), "ci", "run", "--full"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert marker.exists(), "the configured command never ran"
    assert p.returncode == 1, (p.returncode, p.stdout, p.stderr)
    assert "interrupted before a verdict" not in (p.stdout + p.stderr).lower()
    assert (
        G.classify_exit(G.DEFAULT_GATES["ci"], p.returncode, p.stdout + p.stderr).outcome
        == "failed"
    ), (p.returncode, p.stdout, p.stderr)


_QUEUED_CANCEL = (
    "import sys; sys.stderr.write('CI was interrupted before a verdict\\\\n'); sys.exit(2)"
)


def _ci_gate(repo: Path) -> dict:
    _code, out, _err = run_cli(repo, "--json", "show", "T1")
    return json.loads(out)["gates"].get("ci", {})


def _prior_pass_then_queued_cancel(
    repo, tmp_path, *, first_pass: bool, change_tree: bool = False, command: str = _QUEUED_CANCEL
) -> dict:
    tree, _began = _setup(repo, tmp_path)
    assert (
        run_cli(repo, "config", "--set", "gate.ci.command", f'{sys.executable} -c "pass"')[0] == OK
    )
    if first_pass:
        code, out, err = run_cli(tree, "gate", "run", "T1", "ci")
        assert code == OK, out + err
        assert _ci_gate(repo).get("outcome") == "passed"
    if change_tree:
        (tree / "a.py").write_text("changed = 1\n")
    assert (
        run_cli(
            repo,
            "config",
            "--set",
            "gate.ci.command",
            f'{sys.executable} -c "{command}"',
        )[0]
        == OK
    )
    code, out, err = run_cli(tree, "gate", "run", "T1", "ci")
    assert code == 2, out + err
    return _ci_gate(repo)


def test_a_queued_ci_refresh_cancelled_keeps_the_prior_verdict(repo, tmp_path):
    gate = _prior_pass_then_queued_cancel(repo, tmp_path, first_pass=True)
    assert gate.get("outcome") == "passed", gate
    assert "interrupted" in json.dumps(gate), gate  # the attempt is still recorded, as a note
    outcomes = [
        event.kind
        for event in EventLog(repo).read_all()
        if event.subject == "T1"
        and event.data.get("gate") == "ci"
        and event.kind in ("gate.passed", "gate.unavailable")
    ]
    assert outcomes == ["gate.passed", "gate.passed"]


def test_a_queued_ci_cancelled_with_no_prior_verdict_records_unavailable(repo, tmp_path):
    gate = _prior_pass_then_queued_cancel(repo, tmp_path, first_pass=False)
    assert gate.get("outcome") == "unavailable", gate


def test_a_queued_ci_cancelled_after_the_tree_changed_records_unavailable(repo, tmp_path):
    # The earlier verdict is about another tree: it must not be put back.
    gate = _prior_pass_then_queued_cancel(repo, tmp_path, first_pass=True, change_tree=True)
    assert gate.get("outcome") == "unavailable", gate


def test_a_setup_message_that_negates_queue_cancellation_records_unavailable(repo, tmp_path):
    command = (
        "import sys; sys.stderr.write('CI setup failed: it was not interrupted before a verdict'); "
        "sys.exit(2)"
    )
    gate = _prior_pass_then_queued_cancel(repo, tmp_path, first_pass=True, command=command)
    assert gate.get("outcome") == "unavailable", gate


def test_a_queued_ci_cancel_with_no_prior_can_retry_a_failed_outcome_write(repo, monkeypatch):
    from ddflow.api.gates._execute import _record_interrupted_ci

    log = EventLog(repo)

    def busy(_choose):
        raise TimeoutError("fixture append lock timeout")

    monkeypatch.setattr(log, "decide_then_append", busy)
    evidence = {"started_tree_sha": "a+clean", "tail": "CI was interrupted before a verdict"}
    with pytest.raises(TimeoutError, match="fixture append lock timeout"):
        _record_interrupted_ci(
            log, Config(), repo, Item("T1", "task"), evidence, "cancelled", gates={}, forced=False
        )
