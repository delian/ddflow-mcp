"""`ddflow lanes pty` (RS-pty-supervisor): the view's acts over a real supervisor, bounded and fenced."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import time

import pytest

from ddflow.adapters import duplex as DX
from ddflow.adapters import pty as PT
from ddflow.api import lanes_pty as LP
from ddflow.core import outcome as O
from ddflow.services.ptysup import client as CL
from ddflow.services.ptysup import wire as W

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


class _GoneStream:
    """A supervisor that accepts the hello, takes the signal, then exits: the next write breaks."""

    def __init__(self, code: int = errno.EPIPE) -> None:
        self.code = code
        self.sent: list[bytes] = []
        self._reply = W.pack_json(W.ACCEPT, {"state": "running"})

    def send_all(self, data: bytes, timeout: float = 5.0) -> None:
        self.sent.append(data)
        if len(self.sent) > 2:  # hello, signal, then the detach finds nobody
            raise DX.StreamError(self.code, os.strerror(self.code))

    def recv(self, n: int, timeout: float):
        out, self._reply = self._reply, b""
        return out

    def close(self) -> None:
        pass


class _GoneEndpoint:
    name = "gone"

    def __init__(self, code: int = errno.EPIPE) -> None:
        self.code = code

    def connect(self, address: str, timeout: float):
        return _GoneStream(self.code)


def test_a_stop_that_finds_the_supervisor_gone_after_the_hello_is_done_not_broken(tmp_path):
    hello = CL.Hello(name="op")
    got = CL.signal_lane(tmp_path / "s", hello, "STOP", 1, endpoint=_GoneEndpoint())
    assert got.ok, got.reason
    # a signal that is not a stop keeps the strict reading: a broken pipe is a failure
    got = CL.signal_lane(tmp_path / "s", hello, "WINCH", 1, endpoint=_GoneEndpoint())
    assert not got.ok and "Broken pipe" in got.reason
    # nor is a timeout a departed peer: the stop is not known to have happened
    late = CL.signal_lane(tmp_path / "s", hello, "STOP", 1, endpoint=_GoneEndpoint(errno.ETIMEDOUT))
    assert not late.ok


def test_the_view_works_in_a_200_byte_project_path(tmp_path):
    deep = tmp_path
    while len(str(deep).encode()) < 200:
        deep = deep / ("d" * 40)
    proj = deep / "proj"
    proj.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(proj)], check=True)
    (proj / ".ddflow").mkdir()
    (proj / ".ddflow" / "config.toml").write_text(
        '[lanes]\njob_unit = "off"\n[pty_sup]\nexit_linger_s = 0.0\nidle_flush_s = 0.1\nstop_grace_s = 0.5\n'
    )
    script = tmp_path / "echo.py"
    script.write_text("import sys\nprint('ready', flush=True)\nfor l in sys.stdin:\n    pass\n")
    started = LP.lanes_pty(proj, "lane-a", {"cmd": f"{sys.executable} -u {script}"})
    assert started.ok, started.reason
    until(lambda: "ready" in LP.lanes_pty(proj, "lane-a").data["text"], "ready")
    stopped = LP.lanes_pty(proj, "lane-a", {"kind": "stop"})
    assert stopped.ok, stopped.reason
    until(
        lambda: (
            LP.lanes_pty(proj, "lane-a").data["text"].startswith("the supervisor is not running")
        ),
        "the exit",
    )
