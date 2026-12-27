"""A pty supervisor whose folder is deleted ends, with real processes (Bpty-supervisor-orphan). The
rules of it are on fakes in tests/test_pty_supervisor_fakes.py."""

from __future__ import annotations

import os
import shutil
import signal

import pytest
from test_pty_supervisor import ECHO, alive, configured, started, until

from ddflow.adapters import pty as PT
from ddflow.services.ptysup import spec as SP

pytestmark = pytest.mark.skipif(not PT.supported(), reason="needs POSIX ptys")


def test_a_real_supervisor_ends_with_its_lane_when_the_work_directory_is_deleted(repo, tmp_path):
    """Bpty-supervisor-orphan: it left its session and every group, so nothing else ends it."""
    cfg = configured(repo, "stop_grace_s = 0.5\n")
    work = started(repo, cfg, tmp_path, ECHO)
    st = SP.read_state(work)
    pids = [int(st["supervisor_pid"]), int(st["child_pid"])]
    try:
        assert all(alive(p) for p in pids)
        shutil.rmtree(work)
        until(lambda: not any(alive(p) for p in pids), "the lane and its supervisor to end")
        assert not work.exists(), "the last state must not bring the folder back"
    finally:
        for p in pids:
            if alive(p):
                os.kill(p, signal.SIGKILL)
