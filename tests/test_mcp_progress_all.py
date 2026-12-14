"""Every offloaded MCP tool streams `notifications/progress` while it runs, even silent
(B7b3b4cf483): Claude Code aborts a tool call that sends nothing for its idle window."""

from __future__ import annotations

import time

import pytest

from ddflow.core.outcome import Outcome
from ddflow.surfaces import mcp
from ddflow.surfaces.tools import TOOLS


def test_bug_fixed_is_an_offloaded_progress_tool():
    """A synchronous fixed/prefix regression close must not block MCP or run silent."""
    assert "ddflow_bug_fixed" in mcp.OFFLOADED
    assert TOOLS["ddflow_bug_fixed"]["wants_progress"] is True


@pytest.mark.parametrize("name", sorted(mcp.OFFLOADED))
def test_a_silent_offloaded_tool_still_sends_progress(repo, monkeypatch, name):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text("[mcp]\nprogress_s = 0.3\n")
    spec = dict(TOOLS[name])

    def silent(repo_, args, agent, **_kw):  # no on_progress: a gate command with no output
        time.sleep(1.3)
        return Outcome(kind="status", data={"text": "ok"})

    spec["api"] = silent
    monkeypatch.setitem(TOOLS, name, spec)
    needs = {k: "x" for k, v in TOOLS[name]["properties"].items() if v[2]}
    srv = mcp.Server(repo, called_from=repo)
    sent: list[dict] = []
    srv.notify = sent.append
    reply = srv.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": needs, "_meta": {"progressToken": "tok"}},
        }
    )
    beats = [f for f in sent if f.get("method") == "notifications/progress"]
    assert len(beats) >= 2, f"{name} sent {len(beats)} progress frames in 1.3 s: {reply}"
    assert all(f["params"]["progressToken"] == "tok" for f in beats)
    got = [f["params"]["progress"] for f in beats]
    assert got == sorted(set(got)), "progress must strictly increase"


def test_no_token_no_heartbeat(repo, monkeypatch):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text("[mcp]\nprogress_s = 0.3\n")
    spec = dict(TOOLS["ddflow_wait"])
    spec["api"] = lambda *a, **k: (time.sleep(0.8), Outcome(kind="status", data={}))[1]
    monkeypatch.setitem(TOOLS, "ddflow_wait", spec)
    srv = mcp.Server(repo, called_from=repo)
    sent: list[dict] = []
    srv.notify = sent.append
    srv.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_wait", "arguments": {}},
        }
    )
    assert sent == []


def test_progress_from_two_threads_reaches_the_client_in_order(repo):
    """A heartbeat thread and a tool's own lines share one counter: count and send are
    one step, or a slow first send lets a later number overtake it.

    A caller that meets a busy sink does not wait: a writer thread delivers its frame
    later, so joined callers do not mean a delivered frame (Bfa6d44f0b8)."""
    import threading

    srv = mcp.Server(repo, called_from=repo)
    sent: list[int] = []
    first_held, release_first, second_entered, second_sent = (threading.Event() for _ in range(4))

    def notify(frame: dict) -> None:
        n = frame["params"]["progress"]
        if n == 1:
            first_held.set()
            release_first.wait(30)  # outlasts every bounded step taken while it is held
        else:
            second_entered.set()
            time.sleep(0.2)  # a late delivery: only waiting for it sees it
        sent.append(n)
        if n == 2:
            second_sent.set()

    srv.notify = notify
    say = srv._progress({"_meta": {"progressToken": "t"}})
    ts = [threading.Thread(target=say, args=("x",), daemon=True) for _ in range(2)]
    ts[0].start()
    assert first_held.wait(10)
    ts[1].start()
    ts[1].join(5)
    assert not ts[1].is_alive(), "a caller must not wait on a busy sink"
    # A window in which a writer that does not honour the lock would overtake frame 1.
    assert not second_entered.wait(0.5), "frame 2 was sent while frame 1 was still being sent"
    release_first.set()
    ts[0].join(10)
    assert not ts[0].is_alive()
    assert second_sent.wait(10), "the queued frame was never delivered"
    assert sent == [1, 2]


@pytest.mark.parametrize("every", [float("nan"), float("inf"), 0, -1])
def test_a_bad_interval_starts_no_heartbeat(repo, every):
    from ddflow.surfaces.mcp_heartbeat import heartbeat

    said: list[str] = []
    with heartbeat(repo, "t", said.append, every=every):
        time.sleep(0.2)
    assert said == []


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), -1, True, "20"])
def test_the_knob_refuses_a_value_the_heartbeat_cannot_use(bad):
    from ddflow.config import _KNOB_CHECKS

    check = _KNOB_CHECKS["mcp.progress_s"]
    assert check(bad)
    assert not check(0) and not check(20.0)


@pytest.mark.parametrize("token", [["a"], {"a": 1}, True, None])
def test_a_progress_token_that_is_no_string_or_number_is_no_token(repo, token):
    """MCP's token is a string or a number; the sender keys a dict on it, so a list from a
    non-conformant client must not turn into `bad arguments`."""
    srv = mcp.Server(repo, called_from=repo)
    srv.notify = lambda frame: None
    assert srv._progress({"_meta": {"progressToken": token}}) is None


def test_frames_written_from_two_threads_never_interleave(tmp_path):
    import io
    import json
    import threading

    class Slow(io.StringIO):
        def write(self, text):  # a write that yields half way, as a full pipe does
            half = len(text) // 2
            super().write(text[:half])
            time.sleep(0.01)
            return super().write(text[half:])

    out = Slow()
    write = mcp._frame_writer(out)
    ts = [
        threading.Thread(target=lambda n=n: [write({"n": n, "pad": "x" * 50}) for _ in range(5)])
        for n in range(4)
    ]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    rows = [json.loads(line) for line in out.getvalue().splitlines()]
    assert len(rows) == 20


def test_an_unhashable_progress_token_does_not_fail_a_finished_call(repo, monkeypatch):
    spec = dict(TOOLS["ddflow_wait"])
    spec["api"] = lambda *a, **k: Outcome(kind="status", data={"text": "ok"})
    monkeypatch.setitem(TOOLS, "ddflow_wait", spec)
    srv = mcp.Server(repo, called_from=repo)
    srv.notify = lambda frame: None
    srv._says["another call"] = print  # a dict with entries hashes the key it is asked to pop
    reply = srv.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_wait", "arguments": {}, "_meta": {"progressToken": ["a"]}},
        }
    )
    assert "error" not in reply and not reply["result"].get("isError"), reply


def test_the_heartbeat_crosses_the_worker_process_to_the_client(repo):
    """End to end through `_offload`: the worker is a real process, so the token must survive
    the job it is handed and the frames its relay forwards."""
    import io
    import json

    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[mcp]\nprogress_s = 0.4\n[ci]\ncommand = "true"\n'
    )
    msg = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {
            "name": "ddflow_ci",
            "arguments": {"action": "run", "command": "sleep 2.5"},
            "_meta": {"progressToken": "e2e"},
        },
    }
    out = io.StringIO()
    mcp.serve(repo, stdin=io.StringIO(json.dumps(msg) + "\n"), stdout=out, offload=True)
    frames = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    beats = [f for f in frames if f.get("method") == "notifications/progress"]
    assert len(beats) >= 2, frames
    assert {f["params"]["progressToken"] for f in beats} == {"e2e"}
    got = [f["params"]["progress"] for f in beats]
    assert got == sorted(set(got))
    assert frames[-1].get("id") == 7  # the answer follows the beats


def test_progress_message_bound_is_configurable(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text("[mcp]\nprogress_max_message_chars = 7\n")
    srv = mcp.Server(repo, called_from=repo)
    frames = []
    srv.notify = frames.append

    sender = srv._progress({"_meta": {"progressToken": "t"}})
    assert sender is not None
    sender("x" * 700)

    assert len(frames) == 1
    assert frames[0]["params"]["message"] == "xxxxxxx"
    assert frames[0]["params"]["progressToken"] == "t"
    from ddflow.config import _KNOB_CHECKS

    assert _KNOB_CHECKS["mcp.progress_max_message_chars"](0)
    assert not _KNOB_CHECKS["mcp.progress_max_message_chars"](500)


def test_progress_sender_rejects_a_nonpositive_message_bound():
    from ddflow.surfaces.mcp_heartbeat import ProgressSender

    for bad in (0, -1, True, 1.5):
        with pytest.raises(ValueError, match="message_chars"):
            ProgressSender("t", lambda _frame: None, message_chars=bad)


def test_a_relayed_message_is_cut_to_the_senders_bound():
    from ddflow.surfaces.mcp_heartbeat import ProgressSender

    sent = []
    sender = ProgressSender("t", sent.append, message_chars=7)
    sender.relay({"params": {"progress": 1, "message": "  " + "y" * 700}})
    assert sent[0]["params"]["message"] == "yyyyyyy"


def test_an_invalid_configured_bound_keeps_the_default_instead_of_failing_the_call(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text("[mcp]\nprogress_max_message_chars = 0\n")
    srv = mcp.Server(repo, called_from=repo)
    frames = []
    srv.notify = frames.append
    sender = srv._progress({"_meta": {"progressToken": "t"}})
    sender("z" * 700)
    assert len(frames[0]["params"]["message"]) == 500, "fail open to the old limit, never fail"
