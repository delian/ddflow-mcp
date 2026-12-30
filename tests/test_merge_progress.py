"""`ddflow merge` says what it is doing once the commit has landed
(merge-silent-during-post-merge-ci).

The post-merge check and the event-log commit run for minutes after the merge commit is on
the base; the command printed nothing until it finished, and an operator's tool timeout
killed what looked like a hang.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import requires_no_check

OK = 0


def _git(where: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True)


def _landing(repo, monkeypatch) -> None:
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    run_cli(repo, "init")
    requires_no_check(repo)
    (repo / "c.txt").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "c.txt")
    code, out, err = run_cli(repo, "--json", "claim", "T1", agent="alpha")
    assert code == OK, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / "c.txt").write_text("branch\n")
    _git(tree, "commit", "-qam", "branch edit")


def test_merge_prints_progress_on_stderr_once_it_has_landed(repo, monkeypatch):
    _landing(repo, monkeypatch)
    code, out, err = run_cli(repo, "merge", "T1", agent="alpha")
    assert code == OK, out + err
    assert "merging ddflow/T1 into main" in err, err  # before the landing too
    assert "merged T1 into main" in err, err
    # this project has no CI command: the line says there is nothing to run
    assert "post-merge check: nothing to run" in err, err


def test_the_progress_names_the_check_and_the_knob_that_bounds_it(repo, monkeypatch):
    _landing(repo, monkeypatch)
    run_cli(repo, "config", "--set", "ci.command", "echo ok")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ci command", "--no-verify")
    code, out, err = run_cli(repo, "merge", "T1", agent="alpha")
    assert code == OK, out + err
    assert "post-merge check starting" in err and "[ci].timeout_s" in err, err
    assert "post-merge check finished (passed)" in err, err


def test_the_progress_arrives_while_the_post_merge_check_is_still_running(repo, monkeypatch):
    """Not buffered to the end: the line naming the check is read from the live process
    while its check (a 4 s command) has not finished."""
    import contextlib
    import os
    import time

    _landing(repo, monkeypatch)
    run_cli(repo, "config", "--set", "ci.command", "sleep 4; echo ok")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ci command", "--no-verify")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    p = subprocess.Popen(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), "--agent", "alpha", "merge", "T1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    import queue
    import threading

    lines: queue.Queue[str] = queue.Queue()

    def pump() -> None:  # a reader that cannot hang the test: the deadline is on the queue
        for ln in p.stderr:
            lines.put(ln)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    seen = ""
    try:
        deadline = time.monotonic() + 60
        while "post-merge check starting" not in seen and time.monotonic() < deadline:
            with contextlib.suppress(queue.Empty):
                seen += lines.get(timeout=1)
        assert "post-merge check starting" in seen, seen
        assert p.poll() is None, "the check had already finished: the line was buffered to the end"
    finally:
        if p.poll() is None and "post-merge check starting" not in seen:
            p.kill()
        out, err = p.communicate(timeout=120)
    reader.join(timeout=30)
    while not lines.empty():
        seen += lines.get_nowait()
    assert p.returncode == OK, out + err
    assert "post-merge check finished (" in seen + err, seen + err  # communicate may share the pipe


def test_json_output_is_unchanged_and_progress_stays_on_stderr(repo, monkeypatch):
    _landing(repo, monkeypatch)
    code, out, err = run_cli(repo, "--json", "merge", "T1", agent="alpha")
    assert code == OK, out + err
    assert json.loads(out)["id"] == "T1"  # stdout is still exactly the JSON document
    assert "merged T1 into main" in err and "merged T1 into main" not in out


def test_a_failing_progress_line_never_stops_a_landed_merge(repo, monkeypatch):
    import importlib

    M = importlib.import_module("ddflow.api.lifecycle.merge")

    def broken(*_a, **_k):
        raise RuntimeError("config unreadable")

    monkeypatch.setattr(M.CI, "main_command", broken)
    assert M._ci_notice(repo, object()) == "post-merge check starting"
