"""B-gate-run-dies-on-events-lock: a `gate run` whose start needs the events.lock must not
die with a raw `TimeoutError` when another lane holds it past one acquire window. It
retries, visibly, for a bounded time, and gives up cleanly (exit 2) instead of tracebacking
before its command starts."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import run_cli
from helpers import git as _git

from ddflow.api.gates import _run
from ddflow.infra.log import _flock

HOLDER = """
import sys, time
from pathlib import Path
from ddflow.infra.log import _flock
with _flock(Path(sys.argv[1]), 5):
    print("held", flush=True)
    time.sleep(30)
"""


def _hold(lock: Path) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    p = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(lock)], stdout=subprocess.PIPE, text=True, env=env
    )
    assert p.stdout.readline().strip() == "held"
    return p


def test_gate_run_retries_a_held_events_lock_and_stops_cleanly(repo, tmp_path, monkeypatch, capsys):
    ran = tmp_path / "ran"
    run_cli(repo, "init")
    run_cli(repo, "config", "--set", "gate.ci.command", f"touch {shlex.quote(str(ran))}")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    assert run_cli(repo, "claim", "T1")[0] == 0
    # A short acquire window plus a short retry bound keep the test fast; the holder keeps
    # the lock for the whole of it, so the run must give up cleanly, never raise.
    run_cli(repo, "config", "--set", "lease.acquire_timeout_s", "1")
    monkeypatch.setattr(_run, "_GATE_START_LOCK_RETRY_S", 3.0)

    p = _hold(repo / ".ddflow" / "events.lock")
    try:
        t0 = time.monotonic()
        result = _run.run(repo, "T1", "ci", agent="a1")
        elapsed = time.monotonic() - t0
    finally:
        p.kill()
        p.wait()

    assert result.exit == 2, result.reason  # NOTHING: it could not record its start
    assert "could not record its start" in result.reason
    assert result.data["outcome"] == ""
    assert not ran.exists()  # it gave up BEFORE its command ever started
    # It retried for most of the bound (one timed-out acquire, then a wait), not a single
    # acquire that gave up at once, and not far longer than the bound either.
    assert 2.0 <= elapsed < 10.0
    # Retried visibly before giving up: the note names the lock and that it is retrying.
    assert "waiting to record the run start" in capsys.readouterr().err


# A loaded host can take far longer than a quiet one to start `python -m ddflow` and reach
# the gate command, so the readiness wait is bounded generously; it ends at once on the
# real signals (the marker, or the child's exit), never on a short fixed guess.
_STARTUP_LIMIT_S = 180.0


def _wait_for_marker(
    marker: Path, child: subprocess.Popen, limit_s: float = _STARTUP_LIMIT_S
) -> float:
    """Wait for `marker` (the gate command's readiness signal); return the seconds taken.
    An early child exit fails at once with its code and output instead of waiting out the
    limit; a timeout names the elapsed time."""
    t0 = time.monotonic()
    while not marker.exists():
        code = child.poll()
        if code is not None:
            try:  # bounded: a descendant holding the pipe open must not hang the diagnosis
                so, se = child.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                so, se = "", "(output not collected: a descendant holds the pipe)"
            out = f"{so or ''}{se or ''}"
            raise AssertionError(
                f"the gate child exited with code {code} before its command started: {out.strip()[-2000:]}"
            )
        if time.monotonic() - t0 > limit_s:
            raise AssertionError(
                f"the gate command never started within {limit_s:g}s (child still running)"
            )
        time.sleep(0.1)
    return time.monotonic() - t0


def test_a_running_gate_does_not_hold_the_events_lock(repo, tmp_path):
    # The second half of B-gate-run-dies-on-events-lock: a long gate run must record its
    # start (briefly) and then NOT hold events.lock while its command runs, or every other
    # lane's heartbeat blocks behind this run's commit. While the command sleeps, another
    # writer must acquire the lock at once.
    began = tmp_path / "began"
    run_cli(repo, "init")
    run_cli(
        repo,
        "config",
        "--set",
        "gate.ci.command",
        f"touch {shlex.quote(str(began))}; sleep 300",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    assert run_cli(repo, "claim", "T1")[0] == 0

    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    p = subprocess.Popen(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), "gate", "run", "T1", "ci"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        _wait_for_marker(began, p)
        assert p.poll() is None  # the gate is still running while we take the lock
        # Taken while the command runs: a held lock would wait past 5s and raise TimeoutError.
        with _flock(repo / ".ddflow" / "events.lock", 5):
            pass
    finally:
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait(timeout=30)


# --- the startup/readiness wait of the test above, tested on its own -------------------


def test_wait_for_marker_rides_out_a_slow_start(tmp_path):
    # A child that is slow to start (a loaded host) must not fail the wait: the marker is
    # the readiness signal, the limit is only a generous bound.
    marker = tmp_path / "m"
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os,sys,time,pathlib; time.sleep(2); t=sys.argv[1]+'.tmp'; pathlib.Path(t).write_text('ready'); os.replace(t, sys.argv[1]); time.sleep(300)",
            str(marker),
        ],
    )
    try:
        waited = _wait_for_marker(marker, child, limit_s=60)
        # It returned on the marker (written only after the child's delay), with the child
        # still alive: neither a timeout nor an exit ended the wait.
        assert marker.read_text() == "ready"
        assert child.poll() is None
        assert isinstance(waited, float)
    finally:
        child.kill()
        child.wait()


def test_the_default_startup_limit_is_generous_not_the_old_30s_guess():
    # The regression guard for the flake: the old fixed deadline was 30s. The default the
    # events-lock test relies on must stay far above it; the helper must use that default.
    assert _STARTUP_LIMIT_S >= 120
    assert _wait_for_marker.__defaults__ == (_STARTUP_LIMIT_S,)


def test_wait_for_marker_reports_an_early_child_exit_with_its_code_and_output(tmp_path):
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(7)"],
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for_marker(tmp_path / "never", child, limit_s=60)
    except AssertionError as e:
        msg = str(e)
    else:
        raise AssertionError("an exited child must fail the wait")
    assert "exited" in msg and "7" in msg and "boom" in msg


def test_wait_for_marker_notices_a_dead_child_within_one_poll_step(tmp_path, monkeypatch):
    # On a fake clock (no real waiting): the child is already dead, so the helper must
    # report it before it has paused longer than one poll step, however large limit_s is.
    now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda s: now.__setitem__(0, now[0] + s))

    class DeadChild:
        def poll(self):
            return 7

        def communicate(self, timeout=None):
            return "", "boom"

    try:
        _wait_for_marker(tmp_path / "never", DeadChild(), limit_s=600)  # type: ignore[arg-type]
    except AssertionError as e:
        assert "exited with code 7" in str(e)
    else:
        raise AssertionError("an exited child must fail the wait")
    assert now[0] <= 1.0  # at most one short pause passed, not a coarse fixed wait


def test_wait_for_marker_names_the_elapsed_time_when_the_limit_passes(tmp_path):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        try:
            _wait_for_marker(tmp_path / "never", child, limit_s=1)
        except AssertionError as e:
            msg = str(e)
        else:
            raise AssertionError("must time out")
        assert "never started within 1s" in msg
    finally:
        child.kill()
        child.wait()
