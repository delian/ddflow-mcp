"""A pty supervisor whose folder is deleted ends, with real processes (Bpty-supervisor-orphan). The
rules of it are on fakes in tests/test_pty_supervisor_fakes.py."""

from __future__ import annotations

import os
import shutil
import signal

import pytest
from test_pty_supervisor import ECHO, alive, configured, started, until

from ddflow.adapters import pty as PT
from ddflow.services.ptysup import client as CL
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


def test_a_replacement_in_the_same_folder_keeps_its_socket_and_state(repo, tmp_path):
    """The old supervisor notices that the socket there is another one's, and touches nothing."""
    cfg = configured(repo, "stop_grace_s = 0.5\n")
    work = started(repo, cfg, tmp_path, ECHO)
    old = SP.read_state(work)
    shutil.rmtree(SP.folder(work))
    assert started(repo, cfg, tmp_path, ECHO) == work
    new = SP.read_state(work)
    first = [int(old["supervisor_pid"]), int(old["child_pid"])]
    second = [int(new["supervisor_pid"]), int(new["child_pid"])]
    try:
        until(lambda: not any(alive(p) for p in first), "the first lane to end")
        assert all(alive(p) for p in second)
        assert SP.read_state(work)["supervisor_pid"] == second[0]
        assert CL.status(SP.socket_path(work), 5).ok
    finally:
        for p in first + second:
            if alive(p):
                os.kill(p, signal.SIGKILL)
