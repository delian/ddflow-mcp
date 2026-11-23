"""`ddflow lanes pty` (RS-pty-supervisor): the view's acts over a real supervisor, bounded and fenced."""

from __future__ import annotations

import sys
import time

import pytest

from ddflow.adapters import pty as PT
from ddflow.api import lanes_pty as LP
from ddflow.core import outcome as O

pytestmark = pytest.mark.skipif(not PT.supported(), reason="needs POSIX ptys")


def until(pred, what, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if got := pred():
            return got
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture
def lane(repo, tmp_path):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[lanes]\njob_unit = "off"\n[pty_sup]\nexit_linger_s = 0.0\nidle_flush_s = 0.1\nstop_grace_s = 0.5\n'
    )
    script = tmp_path / "echo.py"
    script.write_text(
        "import sys\nprint('ready', flush=True)\nfor l in sys.stdin:\n    print('got', l.strip(), flush=True)\n"
    )
    yield f"{sys.executable} -u {script}"
    LP.lanes_pty(repo, "lane-a", {"kind": "stop"})


def test_start_status_send_and_stop_over_the_view(repo, lane):
    started = LP.lanes_pty(repo, "lane-a", {"cmd": lane})
    assert started.ok, started.reason
    assert "runs under a pty supervisor" in started.data["text"]
    until(
        lambda: "ready" in LP.lanes_pty(repo, "lane-a").data["text"],
        "the lane's first line in the status",
    )
    st = LP.lanes_pty(repo, "lane-a")
    assert (
        st.ok
        and st.data["text"].startswith("pty running")
        and st.data["log"]["pty"]["state"] == "running"
    )
    sent = LP.lanes_pty(repo, "lane-a", {"text": "hello there"})  # a carriage return is added
    assert sent.ok, sent.reason
    until(lambda: "got hello there" in LP.lanes_pty(repo, "lane-a").data["text"], "the echo")
    again = LP.lanes_pty(repo, "lane-a", {"cmd": lane})
    assert not again.ok and "already has a running pty supervisor" in again.reason
    assert LP.lanes_pty(repo, "lane-a", {"kind": "redraw"}).ok
    assert LP.lanes_pty(repo, "lane-a", {"kind": "stop"}).ok
    until(
        lambda: (
            LP.lanes_pty(repo, "lane-a").data["text"].startswith("the supervisor is not running")
        ),
        "the exit",
    )


def test_a_lane_without_a_supervisor_is_nothing_to_show_not_an_error(repo):
    got = LP.lanes_pty(repo, "lane-zz")
    assert got.exit == O.NOTHING and "has no pty supervisor" in got.reason


def test_bad_arguments_are_refused_with_the_vocabulary(repo):
    assert (
        "not one of status, send, stop, redraw"
        in LP.lanes_pty(repo, "lane-a", {"kind": "explode"}).reason
    )
    assert not LP.lanes_pty(repo, "").ok
    assert not LP.lanes_pty(repo, "../x").ok
    assert not LP.lanes_pty(repo, "lane-a", {"cmd": "echo 'unterminated"}).ok


def test_an_act_on_a_lane_nobody_serves_is_refused_not_hung(repo):
    got = LP.lanes_pty(repo, "lane-a", {"text": "x"})
    assert got.exit == O.REFUSED and "no supervisor answers" in got.reason


def test_arguments_that_name_two_acts_are_refused_not_resolved_by_precedence(repo):
    for args in (
        {"kind": "stop", "text": "make release"},
        {"attach": True, "text": "y"},
        {"cmd": "true", "kind": "stop"},
    ):
        got = LP.lanes_pty(repo, "lane-a", args)
        assert not got.ok and "one act at a time" in got.reason, args
    assert "kind=send needs text" in LP.lanes_pty(repo, "lane-a", {"kind": "send"}).reason
