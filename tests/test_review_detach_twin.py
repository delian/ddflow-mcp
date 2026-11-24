"""`review --detach` of an item already being reviewed is refused up front (B6fc5db6a69).

It printed "review detached" and exited 0, then the detached job refused (`this item's gates
are already being reviewed`, `ddflow-job-exit: 2`) in a log nobody read: the caller believed a
review was under way when none had started. The same lock is checked before anything detaches.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

import ddflow.api.review.gate as G
from ddflow.services.gates import running as RUN

pytestmark = pytest.mark.skipif(os.name != "posix", reason="signals and pids are POSIX")


def _live_twin(repo: Path, item: str) -> subprocess.Popen:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    m = RUN.mark_started(repo, item, G._REVIEW_LOCK_GATE, "tree-aaa")
    data = json.loads(Path(m.path).read_text())
    data["pid"] = child.pid
    data["pid_start"] = RUN.proc_start(child.pid)
    Path(m.path).write_text(json.dumps(data))
    return child


def test_detach_is_refused_while_the_item_is_being_reviewed(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    child = _live_twin(repo, "T1")
    try:
        code, out, err = run_cli(repo, "review", "T1", "--detach")
    finally:
        child.kill()
        child.wait(timeout=30)
    assert code != 0, out + err
    assert "already being reviewed" in out + err, out + err
    assert "detached" not in out, out
