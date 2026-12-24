"""A second `gate run` is refused BEFORE the auto-sync moves the tree (B005fb45f81).

A gate run that was still going at 44 minutes was started again: the second call first merged main into
the lane's branch (`worktree.auto_sync`, before a ci / unit_tests gate), which gave the tree a new
identity, so the same-commit twin check that came after it saw "a run on a newer commit" and let a
second live run through. Stopping that duplicate then recorded `unavailable` over the first run's
gate. The twin is looked for on the tree as the caller left it, before anything is changed.
"""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git
from test_gate_run_killed import _start
from whole_suite_asked import whole_suite_asked  # noqa: F401 -- autouse, by import

from ddflow.core.model import fold
from ddflow.infra.log import EventLog

pytestmark = pytest.mark.skipif(os.name != "posix", reason="signals are POSIX")

OK, NOTHING = 0, 2


def _reap(p) -> None:
    if p.poll() is not None:
        return
    os.killpg(p.pid, signal.SIGKILL)
    p.wait(timeout=30)


def _lane(repo: Path, tmp_path: Path) -> tuple[Path, Path]:
    """T1 claimed with its own ddflow worktree whose unit_tests gate sleeps; ``(tree, began)``."""
    began = tmp_path / "began"
    cmd = (
        f"{sys.executable} -c \"import pathlib,time; pathlib.Path({str(began)!r}).write_text('x'); "
        'time.sleep(120)"'
    )
    run_cli(repo, "init")
    assert run_cli(repo, "config", "--set", "gate.unit_tests.command", cmd)[0] == OK
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    assert run_cli(repo, "claim", "T1", agent="impl")[0] == OK
    tree = (repo / fold(EventLog(repo).read_all(), strict=False).items["T1"].worktree).resolve()
    (tree / "a.py").write_text("a = 1\n")
    _git(tree, "add", "a.py")
    _git(tree, "commit", "-qm", "work")
    return tree, began


def test_a_second_run_is_refused_before_main_is_merged_into_the_lane(repo, tmp_path):
    tree, began = _lane(repo, tmp_path)
    first = _start(repo, began)
    try:
        before = _git(tree, "rev-parse", "HEAD")
        (repo / "moved.txt").write_text("main moved on\n")
        _git(repo, "add", "moved.txt")
        _git(repo, "commit", "-qm", "main moves")  # the lane is now behind its base
        code, out, err = run_cli(repo, "gate", "run", "T1", "unit_tests", agent="impl")
        text = out + err
        assert code == NOTHING, text
        assert "already running" in text and f"pid {first.pid}" in text, text
        assert _git(tree, "rev-parse", "HEAD") == before, "the refused call still merged main"
    finally:
        _reap(first)
