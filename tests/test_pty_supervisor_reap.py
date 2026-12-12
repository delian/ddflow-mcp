"""The reap fixture of test_pty_supervisor.py outlasts a slow supervisor stop."""

from __future__ import annotations

import inspect
import os
import time
from types import SimpleNamespace

from tests import test_pty_supervisor as PTY


def test_bpty_reap_wait_too_short_outlasts_a_slow_stop(monkeypatch, tmp_path):
    """A stop took 16.9 s at load 120 (stop_grace_s alone is 10 s): that must not be an error."""
    clock = [0.0]  # a fake clock: no real process, no real wait
    sent = []
    monkeypatch.setattr(PTY.SP, "read_state", lambda work: {"supervisor_pid": 4242})
    monkeypatch.setattr(PTY.SP, "supervisor_alive", lambda st: True)
    monkeypatch.setattr(PTY, "alive", lambda pid: clock[0] < 30.0)
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append(pid))
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    request = SimpleNamespace(node=SimpleNamespace())
    teardown = inspect.unwrap(PTY.reap)(request, tmp_path)  # the fixture itself
    next(teardown)
    request.node.work_dirs.append(tmp_path)
    assert next(teardown, "done") == "done"
    assert sent == [4242] and clock[0] >= 30.0
