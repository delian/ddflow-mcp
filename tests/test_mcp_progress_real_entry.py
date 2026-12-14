"""Progress through the REAL `ddflow-mcp` entry points (MCP-progress-all-calls).

The other progress tests drive `Server`, `serve` or the shim with a fake worker. A client
runs neither: it spawns the shim, which spawns a worker, and a beat has to cross both
processes while the call that owes it is still running, and while another tokened call
waits or runs beside it. `DDFLOW_MCP_SHIM=0` is the in-process entry, where the second
call really is queued behind the first.

The slow call is held by a file the test creates, so nothing here asserts on timing.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# `ddflow_next` blocks until the release file exists, in whichever process serves it: the
# shim's worker argv is fixed, so the stub has to arrive through the interpreter's start-up.
_HOLD = """\
import os, time
if os.environ.get("PROGRESS_HOLD"):
    from ddflow.core.outcome import Outcome
    from ddflow.surfaces.tools import TOOLS

    def held(*_args):
        deadline = time.monotonic() + 60
        while not os.path.exists(os.environ["PROGRESS_HOLD"]) and time.monotonic() < deadline:
            time.sleep(0.01)
        return Outcome(kind="status", data={"text": "ok"})

    TOOLS["ddflow_next"] = {**TOOLS["ddflow_next"], "api": held}
"""


@pytest.mark.parametrize("shim", ["1", "0"], ids=["shim-and-worker", "in-process"])
def test_both_tokened_calls_beat_before_either_is_answered(repo, tmp_path, shim):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text("[mcp]\nprogress_s = 0.1\n", encoding="utf-8")
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(_HOLD, encoding="utf-8")
    release = tmp_path / "release"
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(site), str(ROOT)]),
        "PROGRESS_HOLD": str(release),
        "DDFLOW_MCP_SHIM": shim,
    }
    env.pop("DDFLOW_REPO", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "ddflow.mcpshim.shim", "--repo", str(repo)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        cwd=repo,
        env=env,
    )
    lines: queue.Queue = queue.Queue()

    def send(mid: int, method: str, params: dict) -> None:
        frame = {"jsonrpc": "2.0", "id": mid, "method": method, "params": params}
        proc.stdin.write(json.dumps(frame) + "\n")
        proc.stdin.flush()

    beats: dict[str, list[dict]] = {"first": [], "second": []}
    answered: set[int] = set()

    def read_until(done) -> None:
        deadline = time.monotonic() + 30
        while not done():
            left = deadline - time.monotonic()
            assert left > 0, (beats, answered)
            try:
                frame = json.loads(lines.get(timeout=left))
            except queue.Empty:
                continue
            if frame.get("method") == "notifications/progress":
                beats[frame["params"]["progressToken"]].append(frame["params"])
            else:
                assert "error" not in frame, frame
                answered.add(frame["id"])

    try:  # from here on the child is stopped whatever fails, the reader's start included
        reader = threading.Thread(target=lambda: [lines.put(x) for x in proc.stdout], daemon=True)
        reader.start()
        client = {"name": "probe", "version": "1"}
        send(0, "initialize", {"protocolVersion": "2025-06-18", "clientInfo": client})
        read_until(lambda: 0 in answered)
        for mid, token in ((1, "first"), (2, "second")):
            meta = {"progressToken": token}
            send(mid, "tools/call", {"name": "ddflow_next", "arguments": {}, "_meta": meta})

        read_until(lambda: all(len(b) >= 2 for b in beats.values()))

        assert answered == {0}, "both calls are still held, so neither may be answered"
        for sent in beats.values():
            values = [b["progress"] for b in sent]
            assert values == sorted(set(values)), values
        if shim == "0":
            assert all("queued behind" in b["message"] for b in beats["second"])

        release.touch()
        read_until(lambda: answered == {0, 1, 2})
    finally:
        _stop(proc, release)


def _stop(proc: subprocess.Popen, release: Path) -> None:
    """Release the held call and reap the child; no step's failure skips the reaping or
    replaces the test's own failure."""
    with contextlib.suppress(OSError):
        release.touch()
    with contextlib.suppress(OSError):  # a dead child: close() flushes into a broken pipe
        proc.stdin.close()
    try:
        proc.wait(20)
    except subprocess.TimeoutExpired:
        proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(5)


def test_stop_reaps_a_child_that_already_exited(tmp_path):
    """A dead child with unflushed input makes `stdin.close()` raise; it is reaped anyway."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE, encoding="utf-8")
    deadline = time.monotonic() + 30
    while os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
        assert time.monotonic() < deadline, "the child did not exit"
        time.sleep(0.01)
    proc.stdin.write("unflushed\n")

    _stop(proc, tmp_path / "release")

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
        test_both_tokened_calls_beat_before_either_is_answered(repo, tmp_path, "0")

    assert children and children[-1].returncode is not None
