"""A pty supervisor whose folder is deleted ends, with real processes (Bpty-supervisor-orphan). The
rules of it are on fakes in tests/test_pty_supervisor_fakes.py."""

from __future__ import annotations

import os
import shutil
import signal
import time

import pytest
from test_pty_supervisor import ECHO, alive, child, configured, started, until

from ddflow.adapters import pty as PT
from ddflow.services import lane_iolog as IO
from ddflow.services.ptysup import client as CL
from ddflow.services.ptysup import launch as LA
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


def test_a_work_directory_made_again_shares_nothing_with_the_old_one(repo, tmp_path):
    cfg = configured(repo, "stop_grace_s = 2\n")
    work = started(repo, cfg, tmp_path, ECHO)
    old = SP.read_state(work)
    shutil.rmtree(work)
    assert started(repo, cfg, tmp_path, ECHO) == work
    new = SP.read_state(work)
    first = [int(old["supervisor_pid"]), int(old["child_pid"])]
    second = [int(new["supervisor_pid"]), int(new["child_pid"])]
    try:
        until(lambda: not any(alive(p) for p in first), "the first lane to end")
        assert CL.status(SP.socket_path(work), 5).ok
        assert SP.read_state(work)["supervisor_pid"] == second[0]
        chain = IO.verify(work)
        assert getattr(chain, "ok", chain), chain
    finally:
        for p in first + second:
            if alive(p):
                os.kill(p, signal.SIGKILL)


def test_a_work_directory_has_one_supervisor_also_after_its_folder_was_deleted(repo, tmp_path):
    """Two would write one io log. The next start says why it is refused, and works when the first
    one has ended."""
    # refused after half of start_timeout_s (20), well before the first lane ends
    cfg = configured(repo, "stop_grace_s = 20\n")
    work = started(repo, cfg, tmp_path, ECHO)
    old = SP.read_state(work)
    first = [int(old["supervisor_pid"]), int(old["child_pid"])]
    second: list[int] = []
    try:
        shutil.rmtree(SP.folder(work))
        refused = LA.start(repo, cfg, "lane-a", child(tmp_path, ECHO))
        assert not refused.ok and "still running" in refused.reason, refused
        until(lambda: not any(alive(p) for p in first), "the first lane to end")
        assert started(repo, cfg, tmp_path, ECHO) == work
        new = SP.read_state(work)
        second = [int(new["supervisor_pid"]), int(new["child_pid"])]
        assert CL.status(SP.socket_path(work), 5).ok
        chain = IO.verify(work)
        assert getattr(chain, "ok", chain), chain
    finally:
        for p in first + second:
            if alive(p):
                os.kill(p, signal.SIGKILL)


def test_a_second_start_leaves_a_live_lane_whose_state_is_gone(repo, tmp_path):
    """With no state the launcher cannot see that it runs. It must not take its socket away: a
    supervisor that nobody can reach ends its lane."""
    cfg = configured(repo, "stop_grace_s = 0.5\n")
    work = started(repo, cfg, tmp_path, ECHO)
    st = SP.read_state(work)
    pids = [int(st["supervisor_pid"]), int(st["child_pid"])]
    socket = SP.socket_path(work).stat().st_ino
    try:
        (SP.folder(work) / SP.STATE).unlink()
        refused = LA.start(repo, cfg, "lane-a", child(tmp_path, ECHO))
        assert not refused.ok and "still running" in refused.reason, refused
        assert SP.socket_path(work).stat().st_ino == socket
        time.sleep(1.5)  # three times the grace after which it would stop
        assert all(alive(p) for p in pids) and CL.status(SP.socket_path(work), 5).ok
    finally:
        for p in pids:
            if alive(p):
                os.kill(p, signal.SIGKILL)
