"""The ``pty`` lane transport (RS-pty-supervisor): the `Transport` port over a pty supervisor."""

from __future__ import annotations

import os
import signal
import sys
import textwrap
import time
from pathlib import Path

import pytest

from ddflow.adapters import pty as PT
from ddflow.adapters.transport import TRANSPORTS
from ddflow.config import Config
from ddflow.services import lane_iolog as IO
from ddflow.services.lanes.transport_pty import PtyTransport
from ddflow.services.ptysup import spec as SP

pytestmark = pytest.mark.skipif(not PT.supported(), reason="needs POSIX ptys")


def until(pred, what, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if got := pred():
            return got
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture
def tr(repo, tmp_path):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[lanes]\njob_unit = "off"\n[pty_sup]\nexit_linger_s = 0.0\nidle_flush_s = 0.1\nstop_grace_s = 0.5\n'
    )
    t = PtyTransport(repo, Config.load(repo), timeout_s=5)
    yield t
    for lane in ("lane-a", "lane-b"):
        t.cleanup(lane)


def script(tmp_path: Path, body: str) -> list[str]:
    path = tmp_path / "t.py"
    path.write_text("import sys, time\n" + textwrap.dedent(body))
    return [sys.executable, "-u", str(path)]


def test_the_pty_transport_is_in_the_registry_under_its_name():
    assert TRANSPORTS["pty"] is PtyTransport and PtyTransport.name == "pty"


def test_start_observe_signal_and_the_lane_log_as_plain_text(tr, tmp_path):
    body = "print('\\x1b[31mred\\x1b[0m line one')\nprint('line two')\ntime.sleep(60)\n"
    assert tr.start("lane-a", script(tmp_path, body)).ok
    assert tr.start("lane-a", ["true"]).status == "failed"  # a running lane is not started twice
    st = tr.observe("lane-a")
    assert st.state == "running" and st.pid
    out = tmp_path / "out.log"
    until(
        lambda: (
            tr.copy_out("lane-a", "lane.log", out, 100_000).ok and "line two" in out.read_text()
        ),
        "the log text",
    )
    assert out.read_text().splitlines()[:2] == ["red line one", "line two"]  # the escapes are gone
    assert tr.signal("lane-a", "TERM").ok
    until(lambda: tr.observe("lane-a").state == "stopped", "the lane to be stopped")


def test_a_finished_lane_is_read_from_its_state_file(tr, tmp_path):
    assert tr.start("lane-a", script(tmp_path, "sys.exit(0)")).ok
    until(lambda: tr.observe("lane-a").state == "exited", "exit")
    assert tr.observe("lane-a").exit_code == 0
    assert tr.start("lane-b", script(tmp_path, "sys.exit(4)")).ok
    st = until(lambda: (s := tr.observe("lane-b")) and s.state == "failed" and s, "failed")
    assert st.exit_code == 4


def test_a_dead_supervisor_is_reported_as_failed_with_the_reason(tr, tmp_path):
    assert tr.start("lane-a", script(tmp_path, "time.sleep(60)")).ok
    state = SP.read_state(tr._work("lane-a")[0])
    os.kill(
        state["supervisor_pid"], signal.SIGKILL
    )  # the pty master closes: the kernel hangs the lane up
    until(lambda: not SP.supervisor_alive(state), "the supervisor to die")
    st = tr.observe("lane-a")
    assert st.state == "failed" and "supervisor is gone" in st.detail


def test_unknown_lane_and_bad_names_are_failed_results(tr, tmp_path):
    assert tr.observe("nope").status == "failed"
    assert tr.signal("../x").status == "failed"
    assert tr.copy_out("lane-a", "../../etc/passwd", tmp_path / "x", 10).status == "failed"


def test_copy_in_and_copy_out_move_files_in_the_lane_directory_with_a_cap(tr, tmp_path):
    src = tmp_path / "brief.txt"
    src.write_text("a" * 100)
    assert tr.copy_in("lane-a", src, "brief.txt").ok
    back = tmp_path / "back.txt"
    assert tr.copy_out("lane-a", "brief.txt", back, 1000).ok and back.read_text() == "a" * 100
    over = tmp_path / "over.txt"
    got = tr.copy_out("lane-a", "brief.txt", over, 50)
    assert got.status == "failed" and "cap" in got.detail and not over.exists()


def test_cleanup_stops_the_supervisor_and_keeps_the_io_log(tr, tmp_path):
    assert tr.start("lane-a", script(tmp_path, "print('kept')\ntime.sleep(60)")).ok
    work = tr._work("lane-a")[0]
    until(lambda: (work / IO.FILE).exists() and "kept" in (work / IO.FILE).read_text(), "output")
    state = SP.read_state(work)
    assert tr.cleanup("lane-a").ok
    assert not SP.folder(work).exists() and not SP.supervisor_alive(state)
    assert (work / IO.FILE).exists()  # the durable record is not scratch
    assert tr.cleanup("lane-a").ok  # idempotent


def test_a_fenced_caller_is_refused_before_it_connects(repo, tmp_path):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[lanes]\njob_unit = "off"\n[pty_sup]\nexit_linger_s = 0.0\n'
    )
    cfg = Config.load(repo)
    owner = PtyTransport(repo, cfg, owner="new", epoch=2, timeout_s=5)
    assert owner.start("lane-a", script(tmp_path, "time.sleep(60)")).ok
    try:
        old = PtyTransport(repo, cfg, owner="old", epoch=1, timeout_s=5)
        got = old.signal("lane-a", "HUP")
        assert got.status == "failed" and "stale epoch" in got.detail
        assert owner.signal("lane-a", "HUP").ok
    finally:
        owner.cleanup("lane-a")
