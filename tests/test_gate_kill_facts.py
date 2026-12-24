"""KL-kill-cause: a gate run ended by SIGTERM/SIGHUP/SIGINT records WHO sent it.

463 ci/unit_tests runs were killed by SIGTERM and the record said only "terminated by
SIGTERM": the three candidate fixes (detach, handler, harness timeout) could not be ranked
without the sender. Python's signal API hides ``si_pid``; the run owner takes the signals
with ``sigwaitinfo`` on a watcher thread and records the sender from ``/proc``.

The falsifier is the first test: a helper process (not the test) kills the run with
SIGTERM; on the code before this change the evidence has no sender at all.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git
from whole_suite_asked import whole_suite_asked  # noqa: F401 -- autouse, by import

OK = 0
pytestmark = pytest.mark.skipif(
    not (os.name == "posix" and sys.platform.startswith("linux")),
    reason="si_pid via sigwaitinfo and /proc are Linux",
)


def _setup(repo: Path, tmp_path: Path) -> tuple[Path, Path]:
    began = tmp_path / "began"
    # The command lives in a script, so no path is ever spliced into a shell string.
    script = tmp_path / "sleeper.py"
    script.write_text(
        "import pathlib, sys, time\npathlib.Path(sys.argv[1]).write_text('x')\ntime.sleep(120)\n",
        encoding="utf-8",
    )
    cmd = " ".join(shlex.quote(str(a)) for a in (sys.executable, script, began))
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
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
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


def _helper_kills(target: int, sig: signal.Signals) -> subprocess.Popen:
    """A separate process that sends ``sig`` to ``target`` and then lingers, so its name is
    still readable in /proc when the run looks."""
    code = "import os, sys, time; os.kill(int(sys.argv[1]), int(sys.argv[2])); time.sleep(3)"
    return subprocess.Popen([sys.executable, "-c", code, str(target), str(int(sig))])


def _killed_by_helper(repo: Path, tmp_path: Path, sig: signal.Signals):
    repo, began = _setup(repo, tmp_path)
    p = _start(repo, began)
    helper = _helper_kills(p.pid, sig)
    p.communicate(timeout=60)
    helper.wait(timeout=30)
    return helper, _gate(repo)


def test_a_sigterm_from_a_helper_names_the_helper_as_sender(repo, tmp_path):
    helper, gate = _killed_by_helper(repo, tmp_path, signal.SIGTERM)
    assert gate.get("outcome") == "unavailable", gate
    kill = gate["evidence"]["kill"]
    assert kill["signal"] == "SIGTERM"
    assert kill["sender_pid"] == helper.pid, kill
    assert "python" in kill["sender_comm"], kill
    assert 1 <= len(kill["sender_ancestry"]) <= 5, kill
    assert kill["elapsed_s"] >= 0 and kill["lost_s"] >= 0, kill
    assert isinstance(kill["owner_alive"], bool)
    assert not list(tmp_path.rglob("*.running.*.json"))


@pytest.mark.parametrize("sig", [signal.SIGHUP, signal.SIGINT])
def test_a_sighup_and_a_sigint_name_their_sender_too(repo, tmp_path, sig):
    helper, gate = _killed_by_helper(repo, tmp_path, sig)
    assert gate["outcome"] == "unavailable", gate
    assert gate["evidence"]["kill"]["signal"] == sig.name
    assert gate["evidence"]["kill"]["sender_pid"] == helper.pid


def test_the_gate_command_is_not_left_blocking_signals(repo, tmp_path):
    """The run's children must NOT inherit the watcher's blocked mask: a harness that
    terminates the command's group must still be able to."""
    repo, began = _setup(repo, tmp_path)
    p = _start(repo, began)
    try:
        kids = subprocess.run(
            ["pgrep", "-P", str(p.pid)], capture_output=True, text=True, check=False
        ).stdout.split()
        assert kids, "the run has no child"
        read = 0
        for pid in kids:
            try:
                status = Path(f"/proc/{pid}/status").read_text()
            except (FileNotFoundError, ProcessLookupError):
                continue  # a short-lived helper left after pgrep listed it
            read += 1
            blk = int(
                next(ln for ln in status.splitlines() if ln.startswith("SigBlk")).split()[1], 16
            )
            for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                assert not blk & (1 << (int(s) - 1)), f"child {pid} blocks {s.name}"
        assert read, f"every listed child had left before it could be read: {kids}"
    finally:
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate(timeout=30)


def test_a_child_that_exits_before_it_is_read_is_skipped(repo, tmp_path, monkeypatch):
    """Bkillfactsprocrace: pgrep also lists short-lived children, gone before /proc is read."""
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    real = subprocess.run

    def with_a_child_that_left(args, *a, **kw):
        done = real(args, *a, **kw)
        if args[0] == "pgrep":
            done.stdout = f"{gone.pid}\n{done.stdout}"
        return done

    monkeypatch.setattr(subprocess, "run", with_a_child_that_left)
    test_the_gate_command_is_not_left_blocking_signals(repo, tmp_path)


def test_with_the_knob_off_the_kill_carries_no_facts(repo, tmp_path):
    primary = repo
    repo, began = _setup(repo, tmp_path)
    # Set where it is in force: a run reads the PRIMARY's config, and a committed write made
    # in a linked worktree lands in that worktree's file and takes effect only when its
    # branch lands (B542ea15064; the next test holds that half).
    assert run_cli(primary, "config", "--set", "gates.record_kill_facts", "false")[0] == OK
    p = _start(repo, began)
    helper = _helper_kills(p.pid, signal.SIGTERM)
    p.communicate(timeout=60)
    helper.wait(timeout=30)
    gate = _gate(repo)
    assert gate.get("outcome") == "unavailable", gate
    assert "kill" not in gate["evidence"], gate
    assert gate["evidence"]["terminated_by"] == "SIGTERM"


def test_a_knob_written_in_the_worktree_is_not_in_force_until_its_branch_lands(repo, tmp_path):
    """The other half (Bddd1152880): an agent turning the knob off from its own worktree
    changes its branch's file and says so; the run still records the kill facts, because
    no committed setting takes effect before it lands through the branch."""
    primary = repo
    repo, began = _setup(repo, tmp_path)
    code, out, err = run_cli(repo, "config", "--set", "gates.record_kill_facts", "false")
    assert code == OK, out + err
    assert "takes effect when the branch lands" in out, out
    assert "record_kill_facts" in (repo / ".ddflow" / "config.toml").read_text("utf-8")
    assert "record_kill_facts" not in (primary / ".ddflow" / "config.toml").read_text("utf-8")
    p = _start(repo, began)
    helper = _helper_kills(p.pid, signal.SIGTERM)
    p.communicate(timeout=60)
    helper.wait(timeout=30)
    gate = _gate(repo)
    assert gate.get("outcome") == "unavailable", gate
    assert gate["evidence"]["kill"]["sender"] == "known", gate


def test_proc_reader_names_a_live_process_and_its_ancestry():
    from ddflow.services.gates import kill_facts as K

    me = os.getpid()
    f = K.sender_facts(me)
    assert f["sender_pid"] == me
    assert f["sender_comm"]
    assert f["sender_ancestry"][0] == f["sender_comm"]
    assert len(f["sender_ancestry"]) <= 5


def test_an_unknown_sender_is_recorded_as_unknown_never_omitted():
    from ddflow.services.gates import kill_facts as K

    f = K.sender_facts(0)
    assert f["sender"] == "unknown"
    assert f["sender_pid"] == 0
    f2 = K.sender_facts(2**22 + 12345)  # no such process: it exited before we looked
    assert f2["sender_pid"] == 2**22 + 12345
    assert f2["sender_comm"] == "unreadable"


def test_a_command_killed_by_a_signal_records_the_signal_with_an_unknown_sender():
    from ddflow.services.gates import kill_facts as K

    f = K.child_kill({"exit": -15, "elapsed_s": 100.0, "waited_s": 40.0})
    assert f["signal"] == "SIGTERM"
    assert f["sender"] == "unknown" and f["sender_pid"] == 0
    assert f["elapsed_s"] == 100.0 and f["lost_s"] == 60.0
    assert f["owner_alive"] is True
    assert K.child_kill({"exit": 1}) == {}
    assert K.child_kill({"exit": -11}) == {}  # a crash (SIGSEGV) is the command's own failure
    assert K.child_kill({"exit": 0}) == {}


def test_children_of_a_blocked_owner_start_with_the_signals_unblocked():
    """`proc.run`/`popen` clear the owner's block in the child (a mask survives exec), and
    add nothing (no preexec_fn, so the plain fast spawn) where nothing is blocked."""
    from ddflow.adapters import proc as P

    assert P.inherit_unblocked({"cwd": "x"}) == {"cwd": "x"}
    nums = [signal.SIGTERM, signal.SIGHUP, signal.SIGINT]
    old = signal.pthread_sigmask(signal.SIG_BLOCK, nums)
    try:
        assert "preexec_fn" in P.inherit_unblocked({})
        out = P.run(["grep", "SigBlk", "/proc/self/status"], capture_output=True, text=True).stdout
        assert not any(int(out.split()[1], 16) & (1 << (int(s) - 1)) for s in nums), out
        p = P.popen(["grep", "SigBlk", "/proc/self/status"], stdout=P.PIPE, text=True)
        child_mask = int(p.communicate()[0].split()[1], 16)
        assert not any(child_mask & (1 << (int(s) - 1)) for s in nums)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def test_a_callable_record_flag_is_read_after_the_handlers_stand():
    """A slow config read must not leave a window with no handler (review #1): the flag may be
    a callable, evaluated once the fallback handlers are installed."""
    from ddflow.services.gates import kill_facts as K

    seen = []

    def flag():
        seen.append(signal.getsignal(signal.SIGTERM))
        return False

    before = signal.getsignal(signal.SIGTERM)
    with K.capturing(lambda w, n: RuntimeError(n), flag) as w:
        assert w.record is False
    assert seen and seen[0] is not before  # a handler stood while the flag was read
    assert signal.getsignal(signal.SIGTERM) is before  # and is restored


def test_the_wake_up_signal_is_unblocked_even_if_the_owner_blocked_it():
    from ddflow.services.gates import kill_facts as K

    old = signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGUSR2])
    try:
        with K.capturing(lambda w, n: RuntimeError(n)):
            assert signal.SIGUSR2 not in signal.pthread_sigmask(signal.SIG_BLOCK, [])
        assert signal.SIGUSR2 in signal.pthread_sigmask(signal.SIG_BLOCK, [])  # as it was
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def test_an_explicit_none_preexec_fn_still_gets_the_unblock():
    """`preexec_fn=None` is no hook (review): the child must still not inherit the block."""
    from ddflow.adapters import proc as P

    old = signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM])
    try:
        assert P.inherit_unblocked({"preexec_fn": None}).get("preexec_fn") is not None
        mine = lambda: None  # noqa: E731
        assert (
            P.inherit_unblocked({"preexec_fn": mine})["preexec_fn"] is mine
        )  # a caller's own stays
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def test_pthread_sigmask_works_on_a_worker_thread():
    """Review claim refuted: `inherit_unblocked` reads the mask from any thread."""
    import threading

    from ddflow.adapters import proc as P

    out = {}

    def work():
        signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGHUP])
        out["kw"] = P.inherit_unblocked({})

    t = threading.Thread(target=work)
    t.start()
    t.join()
    assert "preexec_fn" in out["kw"]
