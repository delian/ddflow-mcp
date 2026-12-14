"""The real-entry progress test never leaves its child process behind (Bprogress-test-reap).

Apart from the test it guards, so a mutation of that file's cleanup reaches these.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import pytest

from tests import test_mcp_progress_real_entry as entry


def test_stop_reaps_a_child_that_already_exited(tmp_path):
    """A dead child with unflushed input makes `stdin.close()` raise; it is reaped anyway."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE, encoding="utf-8")
    deadline = time.monotonic() + 30
    while os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
        assert time.monotonic() < deadline, "the child did not exit"
        time.sleep(0.01)
    proc.stdin.write("unflushed\n")

    entry._stop(proc, tmp_path / "release")

    assert proc.returncode == 0


def test_a_reader_that_cannot_start_still_stops_the_child(repo, tmp_path, monkeypatch):
    children: list[subprocess.Popen] = []
    real = subprocess.Popen

    def recorded(*args, **kwargs):
        children.append(real(*args, **kwargs))
        return children[-1]

    def refused(_thread):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(subprocess, "Popen", recorded)
    monkeypatch.setattr(threading.Thread, "start", refused)

    with pytest.raises(RuntimeError, match="new thread"):
        entry.test_both_tokened_calls_beat_before_either_is_answered(repo, tmp_path, "0")

    assert children and children[-1].returncode is not None
