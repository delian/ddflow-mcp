"""The suite-side owner watchdog (DX-ci-suite-owner-watchdog): `ddflow ci run` hands its suite
an owner pid and an overall deadline; the pytest plugin ends the session when the owner is gone or
the deadline has passed, so a suite cannot outlive its run even where the process-group kill or a
scope did not reach it. The per-test `--timeout` does not bound the whole run; the deadline does."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ddflow.services.ci import owner_watchdog as OW

#: The ddflow tree root, so a subprocess pytest can `-p ddflow.services.ci.owner_watchdog`.
ROOT = str(Path(__file__).resolve().parents[1])
PLUGIN = "ddflow.services.ci.owner_watchdog"

_STRIP = (
    "PYTEST_ADDOPTS", "PY_COLORS", "PYTHONPATH",
    "DDFLOW_CI_OWNER_PID", "DDFLOW_CI_DEADLINE", "DDFLOW_CI_CUT_FILE",
)  # fmt: skip


def _env(extra: dict[str, str]) -> dict[str, str]:
    """A subprocess environment with the OUTER run's ci handoff and trace opts gone (this file
    runs inside `ddflow ci run`, itself a watched run) and ``extra`` on top. ``PYTHONPATH`` points
    at the ddflow tree so `-p ddflow.services.ci.owner_watchdog` imports."""
    base = {
        k: v
        for k, v in os.environ.items()
        if k not in _STRIP and not k.startswith("DDFLOW_FAILED_FIRST_")
    }
    base["PYTHONPATH"] = ROOT
    return base | extra


def _pytest(
    tmp_path: Path, body: str, env: dict[str, str], *, timeout: float
) -> subprocess.CompletedProcess:
    """Run ``body`` as the suite under test, with the plugin loaded by `-p`; return the run."""
    (tmp_path / "test_suite.py").write_text(body)
    return subprocess.run(
        [
            sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "--color=no",
            "-p", PLUGIN, "--rootdir", str(tmp_path),
        ],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=timeout,
    )  # fmt: skip


def _dead(owner: subprocess.Popen) -> int:
    """``owner``'s pid, once the process is gone and reaped (its pid is then not alive)."""
    owner.terminate()
    owner.wait(timeout=5)
    return owner.pid


def test_owner_env_defaults_the_owner_to_this_process():
    env = OW.owner_env(123.5)
    assert env[OW.OWNER_PID_VAR] == str(os.getpid())
    assert env[OW.DEADLINE_VAR] == "123.5"


def test_owner_env_takes_the_owner_given():
    assert OW.owner_env(1.0, owner_pid=42) == {OW.OWNER_PID_VAR: "42", OW.DEADLINE_VAR: "1.0"}


def test_abort_reason_sees_a_live_owner_and_a_past_deadline():
    future = time.monotonic() + 60
    assert OW.abort_reason(os.getpid(), future) == ""
    assert OW.abort_reason(os.getpid(), future - 120) == OW.DEADLINE_PAST


def test_abort_reason_names_the_gone_owner():
    owner = subprocess.Popen([sys.executable, "-c", ""])
    dead = _dead(owner)
    assert OW.pid_alive(os.getpid())
    assert OW.pid_alive(1)  # pid 1 is init/launchd: a live process, not "no owner"
    assert not OW.pid_alive(dead)
    assert OW.pid_alive(0) is False  # 0 is no process (kill(0, 0) probes the whole group)
    assert OW.abort_reason(dead, time.monotonic() + 60) == f"{OW.OWNER_GONE} (pid {dead})"


def test_an_unhanded_suite_is_not_watched(tmp_path):
    """Without the handoff env the plugin is inert: a plain suite runs to the end to a verdict."""
    run = _pytest(tmp_path, "def test_ok():\n    assert True\n", _env({}), timeout=30)
    assert run.returncode == 0, run.stderr


def test_the_ci_run_hands_the_suite_its_owner_and_deadline(repo):
    """`ddflow ci run` exports the handoff into the command's environment, so the plugin arms."""
    from conftest import run_cli

    from ddflow.config import Config
    from ddflow.services import ci as CI

    run_cli(repo, "init")
    res = CI.run(repo, Config.load(repo), command="env", timeout_s=60)
    assert res.status == "passed", (res.status, res.reason, res.output_tail)
    assert f"{OW.OWNER_PID_VAR}={os.getpid()}" in res.output
    assert f"{OW.DEADLINE_VAR}=" in res.output


def test_the_deadline_ends_the_suite_with_the_reason(tmp_path):
    """A run past its overall deadline ends before its one slow test could, says why, and writes
    the cut file the run named -- the side channel the run reads instead of the output
    (Bbf2de58397)."""
    cut = tmp_path / "cut"
    env = _env({
        OW.OWNER_PID_VAR: str(os.getpid()), OW.DEADLINE_VAR: repr(time.monotonic() + 1),
        OW.CUT_FILE_VAR: str(cut),
    })  # fmt: skip
    run = _pytest(tmp_path, "import time\ndef test_slow():\n    time.sleep(30)\n", env, timeout=30)
    assert run.returncode == 1, run.stderr
    assert OW.DEADLINE_PAST in run.stderr
    assert OW.was_cut(env) and cut.read_text().strip() == env[OW.DEADLINE_VAR]


def test_every_later_stages_own_watchdog_writes_the_cut_file_again(tmp_path):
    """The run clears the cut file before each stage; each stage is its own suite process with its
    own watchdog, so a stage started after the deadline is told cut too, not failed."""
    env = _env({
        OW.OWNER_PID_VAR: str(os.getpid()), OW.DEADLINE_VAR: repr(time.monotonic() - 1),
        OW.CUT_FILE_VAR: str(tmp_path / "cut"),
    })  # fmt: skip
    for _stage in ("selected", "always"):
        OW.clear_cut(env)
        run = _pytest(tmp_path, "def test_ok():\n    pass\n", env, timeout=60)
        assert run.returncode == 1 and OW.was_cut(env), (_stage, run.stdout, run.stderr)


def test_a_suite_that_only_prints_the_words_writes_no_cut_file(tmp_path):
    cut = tmp_path / "cut"
    env = _env({
        OW.OWNER_PID_VAR: str(os.getpid()), OW.DEADLINE_VAR: repr(time.monotonic() + 600),
        OW.CUT_FILE_VAR: str(cut),
    })  # fmt: skip
    body = f"def test_says():\n    print({'ddflow: ' + OW.DEADLINE_PAST!r})\n    assert False\n"
    run = _pytest(tmp_path, body, env, timeout=60)
    assert run.returncode == 1 and not cut.exists(), run.stdout


def test_the_owner_killed_mid_run_ends_the_suite_within_seconds(tmp_path):
    """The owner dies while the suite's one test is still sleeping; the suite notices its owner is
    gone and ends at the next poll, far below the test's own 30 s."""
    marker = tmp_path / "started"
    body = (
        "import time\n"
        "from pathlib import Path\n"
        "def test_slow():\n"
        f"    Path({str(marker)!r}).write_text('running')\n"
        "    time.sleep(30)\n"
    )
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    env = _env({OW.OWNER_PID_VAR: str(owner.pid), OW.DEADLINE_VAR: repr(time.monotonic() + 60)})
    (tmp_path / "test_suite.py").write_text(body)
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "--color=no",
            "-p", PLUGIN, "--rootdir", str(tmp_path),
        ],
        cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        _wait_for(marker)
        owner.terminate()
        owner.wait(timeout=5)
        _out, err = proc.communicate(timeout=30)
    finally:
        proc.kill()
    assert proc.returncode == 1, err
    assert OW.OWNER_GONE in err


def _wait_for(path: Path) -> None:
    """Bounds how long we wait for the suite's test to have started before killing its owner."""
    deadline = time.monotonic() + 30
    while not path.exists():
        if time.monotonic() > deadline:
            pytest.fail(f"{path} never appeared: the suite never started its test")
        time.sleep(0.05)
