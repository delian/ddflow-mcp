"""The `ProcControl` port: the default adapter's behaviour and the fake's (CONFORMANCE).

The real adapter is only ever pointed at processes THIS test spawns itself, in a session of
their own; nothing here signals a process it did not start.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time

from ddflow.adapters import proccontrol as PC
from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.proccontrol import FakeProcControl
from ddflow.adapters.proccontrol import ProcControl, ProcState

NO_SUCH_PID = 2**22 + 12345  # beyond pid_max on any Linux default


def proc_control_conformance(t: ProcControl) -> None:
    assert isinstance(t.boot_id(), str)
    assert t.inspect(NO_SUCH_PID) is None
    assert t.inspect(0) is None and t.inspect(-5) is None
    assert t.signal(NO_SUCH_PID, signal.SIGTERM) is False
    assert t.signal(NO_SUCH_PID, signal.SIGTERM, group=True) is False
    assert t.signal(0, signal.SIGTERM) is False and t.signal(1, signal.SIGTERM) is False
    assert isinstance(t.own_pid(), int) and t.own_pid() > 0
    assert isinstance(t.own_pgid(), int) and t.own_pgid() > 0


CONFORMANCE = {
    "ProcControl": {
        "real": lambda monkeypatch: PC.SystemProcControl(),
        "fake": lambda cls: cls(),
        "cases": proc_control_conformance,
    }
}


def test_the_adapter_and_the_fake_satisfy_the_port():
    assert isinstance(PC.SystemProcControl(), ProcControl)
    assert isinstance(FakeProcControl(), ProcControl)
    assert FAKES["ProcControl"] is FakeProcControl


def _child(**kw) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        **kw,
    )


def _wait_gone(t, pid, start, limit=5.0):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        got = t.inspect(pid)
        if got is None or got.start != start:
            return True
        time.sleep(0.02)
    return False


def test_the_real_adapter_reads_the_identity_of_a_process_it_spawned_and_stops_its_group():
    t = PC.SystemProcControl()
    child = _child()
    try:
        got = None
        for _ in range(100):  # the child execs: wait for its argv to be the interpreter's
            got = t.inspect(child.pid)
            if got and "time.sleep(60)" in " ".join(got.argv):
                break
            time.sleep(0.02)
        assert got is not None and got.pid == child.pid
        assert got.start.isdigit() and got.pgid == child.pid, "start_new_session: its own group"
        assert got.ppid == t.own_pid()
        assert got.pgid != t.own_pgid()
        assert t.signal(child.pid, signal.SIGTERM, group=True) is True
        child.wait(timeout=5)  # reaped here, so it is not a zombie
        assert child.returncode == -signal.SIGTERM
        assert t.inspect(child.pid) is None
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=5)


def test_a_zombie_is_not_live():
    t = PC.SystemProcControl()
    child = _child()
    try:
        child.terminate()
        # not waited on yet: a zombie for a moment
        assert _wait_gone(t, child.pid, "")
    finally:
        child.wait(timeout=5)


def test_the_fake_ends_a_signalled_process_but_a_stubborn_one_ignores_term():
    a = ProcState(10, "5", ("a",), 10, 1)
    b = ProcState(11, "6", ("b",), 11, 1)
    t = FakeProcControl([a, b], stubborn={11})
    assert t.signal(10, signal.SIGTERM) is True and t.inspect(10) is None
    assert t.signal(11, signal.SIGTERM) is True and t.inspect(11) == b
    assert t.signal(11, signal.SIGKILL) is True and t.inspect(11) is None
    assert t.signals == [(10, 15, False), (11, 15, False), (11, 9, False)]


def test_the_fake_group_signal_reaches_the_group():
    t = FakeProcControl(
        [ProcState(20, "1", ("l",), 20, 1), ProcState(21, "2", ("c",), 20, 20)]
    )
    assert t.signal(20, signal.SIGTERM, group=True) is True
    assert t.table == {}
