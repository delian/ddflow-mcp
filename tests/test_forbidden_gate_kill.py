"""A kill of a live gate run's pid is refused by the command hook (Bdc36133113).

A zsh under a kilo agent SIGTERMed detached `gate run`s; the running registry names the pid.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpers import git as _git

from ddflow.config import Config
from ddflow.services import forbidden as FB
from ddflow.services.gates import running as R


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    return tmp_path


def test_a_kill_of_a_live_gate_run_pid_is_refused(tmp_path):
    repo = _repo(tmp_path)
    m = R.mark_started(repo, "T1", "unit_tests")
    assert m is not None
    try:
        r = FB.check(f"kill -TERM {os.getpid()}", Config(), cwd=repo)
        assert r is not None and "T1 unit_tests" in r.message()
        assert FB.check(f"kill -9 -- -{os.getpid()}", Config(), cwd=repo) is not None
        assert FB.check(f"kill -0 {os.getpid()}", Config(), cwd=repo) is None  # a liveness probe
        assert FB.check("kill 999999", Config(), cwd=repo) is None
        assert FB.check(f"echo kill {os.getpid()}", Config(), cwd=repo) is None
    finally:
        R.clear_started(m)
    assert FB.check(f"kill {os.getpid()}", Config(), cwd=repo) is None


def test_the_session_lift_lets_a_gate_kill_through(tmp_path):
    repo = _repo(tmp_path)
    m = R.mark_started(repo, "T1", "unit_tests")
    try:
        env = {FB.ENV_ALLOW: "all"}
        assert FB.check(f"kill {os.getpid()}", Config(), cwd=repo, env=env) is None
    finally:
        R.clear_started(m)


def test_a_gate_run_in_a_lane_worktree_is_seen_from_the_primary(tmp_path):
    repo = _repo(tmp_path)
    lane = repo / ".ddflow" / "worktrees" / "lane1"
    lane.mkdir(parents=True)
    m = R.mark_started(lane, "T2", "ci")
    try:
        r = FB.check(f"kill {os.getpid()}", Config(), cwd=repo)
        assert r is not None and "T2 ci" in r.message()
    finally:
        R.clear_started(m)
