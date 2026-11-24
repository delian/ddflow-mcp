"""The `Pty`, `Terminal` and `Detach` ports: the same cases against the OS adapters (a real pty, a
real terminal made from a second pty, a real fork) and the shipped fakes."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

import pytest

from ddflow.adapters import pty as PT
from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.pty import FakeDetach, FakePty, FakePtySession, FakeTerminal
from ddflow.adapters.pty import Detach, OsDetach, OsPty, OsTerminal, Pty, PtySession, Terminal

ECHO = """
import sys
for line in sys.stdin:
    line = line.rstrip("\\r\\n")
    print(line, flush=True)
    if line.startswith("exit "):
        sys.exit(int(line.split()[1]))
"""


def _argv(pty: Pty) -> list[str]:
    if isinstance(pty, FakePty):
        return ["echo-child"]
    path = Path(tempfile.mkdtemp(prefix="pty")) / "echo.py"
    path.write_text(ECHO)
    return [sys.executable, "-u", str(path)]


def _read_until(session: PtySession, needle: bytes, timeout: float = 10.0) -> bytes:
    got = b""
    end = time.monotonic() + timeout
    while needle not in got and time.monotonic() < end:
        data = session.read(4096)
        if data is None:
            time.sleep(0.02)
        elif data == b"":
            break
        else:
            got += data
    return got


def _write_all(session: PtySession, data: bytes, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while data and time.monotonic() < end:
        n = session.write(data)
        data = data[n:]
        if not n:
            time.sleep(0.01)
    assert not data, "the child did not take its input"


def pty_conformance(pty: Pty) -> None:
    """What every Pty does, real or fake."""
    assert pty.unsupported() == ""
    session = pty.spawn(_argv(pty), cwd=None, env=dict(os.environ), rows=30, cols=100)
    try:
        assert isinstance(session.process_id(), int) and session.process_id() > 0
        assert session.poll() is None and isinstance(session.fileno(), int)
        _write_all(session, b"hello there\n")
        assert b"hello there" in _read_until(session, b"hello there")
        session.resize(40, 120)  # does not raise; the child is told with SIGWINCH, not by this
        assert session.signal_group(signal.SIGWINCH) is True
        _write_all(session, b"exit 3\n")
        end = time.monotonic() + 10
        while session.poll() is None and time.monotonic() < end:
            time.sleep(0.02)
        assert session.poll() == 3  # the exit code, as the child gave it
        end = time.monotonic() + 5
        while True:  # what is left drains, then the pty reads as closed
            data = session.read(4096)
            if data == b"" or time.monotonic() > end:
                break
            if data is None:
                time.sleep(0.02)
        assert data == b""
        assert session.signal_group(signal.SIGTERM) is False  # gone: nothing to signal
    finally:
        session.close()
        session.close()  # closing twice is harmless


class _Rig:
    """What a test needs of a terminal, real or fake: type, see the screen, resize the window."""

    def __init__(self, feed, shown, resize) -> None:
        self.feed, self.shown, self.resize = feed, shown, resize


def _real_terminal(monkeypatch) -> OsTerminal:
    master, slave = os.openpty()
    termios.tcsetwinsize(slave, (24, 80))
    t = OsTerminal(slave, slave)
    monkeypatch.setattr(t, "_pty_pair", (master, slave), raising=False)

    def resize(rows: int, cols: int) -> None:
        termios.tcsetwinsize(master, (rows, cols))
        os.kill(
            os.getpid(), signal.SIGWINCH
        )  # the kernel signals the foreground group of a real terminal

    def shown() -> bytes:
        os.set_blocking(master, False)
        out = b""
        time.sleep(0.05)
        try:
            while chunk := os.read(master, 4096):
                out += chunk
        except (BlockingIOError, OSError):
            pass
        return out

    t._rig = _Rig(lambda data: os.write(master, data), shown, resize)  # type: ignore[attr-defined]
    return t


def _fake_terminal(cls) -> FakeTerminal:
    t = cls()
    t._rig = _Rig(t.type, lambda: bytes(t.screen), t.resize_to)  # type: ignore[attr-defined]
    return t


def terminal_conformance(t: Terminal) -> None:
    """What every Terminal does, real or fake."""
    rig = t._rig  # type: ignore[attr-defined]
    assert t.size() == (24, 80)
    with t.interactive() as is_tty:
        assert is_tty is True
        rig.feed(b"typed\n" if not isinstance(t, OsTerminal) else b"typed")
        end = time.monotonic() + 3
        got = b""
        while b"typed" not in got and time.monotonic() < end:
            got += t.read(100)
        assert b"typed" in got
        assert t.resized() is False
        rig.resize(50, 132)
        assert t.resized() is True and t.resized() is False  # said once
        assert t.size() == (50, 132)
        t.write(b"on screen")
    assert b"on screen" in rig.shown()
    assert isinstance(t.fileno(), int)


class _Calls:
    def __init__(self, d: Detach) -> None:
        self.d = d


def detach_conformance(d: Detach) -> None:
    """What every Detach has: its two verbs. The real fork is exercised in a child process below."""
    assert callable(d.detach) and callable(d.redirect) and callable(d.handle_stop)


CONFORMANCE = {
    "Pty": {"real": lambda monkeypatch: OsPty(), "cases": pty_conformance},
    "Terminal": {"real": _real_terminal, "fake": _fake_terminal, "cases": terminal_conformance},
    "Detach": {"real": lambda monkeypatch: OsDetach(), "cases": detach_conformance},
}


def test_the_adapters_and_the_fakes_satisfy_the_ports():
    assert isinstance(OsPty(), Pty) and isinstance(FakePty(), Pty)
    assert isinstance(OsTerminal(), Terminal) and isinstance(FakeTerminal(), Terminal)
    assert isinstance(OsDetach(), Detach) and isinstance(FakeDetach(), Detach)
    assert (
        FAKES["Pty"] is FakePty
        and FAKES["Terminal"] is FakeTerminal
        and FAKES["Detach"] is FakeDetach
    )
    session = FakePty().spawn(["x"], cwd=None, env={}, rows=1, cols=1)
    assert isinstance(session, PtySession) and isinstance(session, FakePtySession)


# -- the OS pty -----------------------------------------------------------------------------------


def test_the_child_has_the_given_size_env_and_cwd_and_the_pty_as_its_controlling_terminal(tmp_path):
    prog = (
        "import os, sys\n"
        "cols, rows = os.get_terminal_size()\n"
        "print('size', rows, cols, 'cwd', os.getcwd(), 'x', os.environ.get('RS_X'), 'tty', os.isatty(0), "
        "'ctty', os.getpgrp() == os.tcgetpgrp(0), flush=True)\n"
    )
    script = tmp_path / "p.py"
    script.write_text(prog)
    session = OsPty().spawn(
        [sys.executable, str(script)],
        cwd=str(tmp_path),
        env={**os.environ, "RS_X": "yes"},
        rows=33,
        cols=111,
    )
    try:
        text = _read_until(session, b"ctty").decode()
    finally:
        session.close()
    assert "size 33 111" in text and f"cwd {tmp_path}" in text and "x yes" in text
    assert (
        "tty True" in text and "ctty True" in text
    )  # setsid + TIOCSCTTY: Ctrl-C reaches the group


def test_a_command_that_cannot_start_raises_and_leaks_no_descriptor():
    before = len(os.listdir("/proc/self/fd"))
    with pytest.raises(OSError):
        OsPty().spawn(["/nonexistent/program-xyz"], cwd=None, env={}, rows=24, cols=80)
    assert len(os.listdir("/proc/self/fd")) == before


def test_a_session_killed_by_a_signal_reports_minus_that_signal():
    session = OsPty().spawn(["sleep", "30"], cwd=None, env=dict(os.environ), rows=24, cols=80)
    try:
        assert session.signal_group(signal.SIGKILL) is True
        end = time.monotonic() + 5
        while session.poll() is None and time.monotonic() < end:
            time.sleep(0.02)
        assert session.poll() == -signal.SIGKILL
    finally:
        session.close()


def test_the_compatibility_names_keep_working():
    assert PT.supported() is True and PT.unsupported() == ""
    for name in ("connect_unix", "listen_unix", "read_nb", "set_nonblocking"):
        assert callable(getattr(PT, name))


# -- the OS detach (a fork cannot run inside pytest) ---------------------------------------------


def test_detach_forks_the_child_into_a_session_with_its_stdio_on_the_log(tmp_path):
    log = tmp_path / "d.log"
    code = (
        "import os, sys, time\n"
        "from ddflow.adapters.pty import OsDetach\n"
        f"fd = os.open({str(log)!r}, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)\n"
        "d = OsDetach()\n"
        "if not d.detach():\n"
        "    sys.exit(0)\n"
        "d.redirect(fd)\n"
        "print('child', os.getsid(0) == os.getpid(), flush=True)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30, check=False
    )
    assert (
        done.returncode == 0 and done.stdout == ""
    )  # the parent returned at once and printed nothing
    end = time.monotonic() + 10
    while time.monotonic() < end and "child" not in (log.read_text() if log.exists() else ""):
        time.sleep(0.05)
    assert "child True" in log.read_text()


def test_handle_stop_runs_the_callback_on_term_and_int_and_ignores_a_hangup():
    code = (
        "import os, signal\n"
        "from ddflow.adapters.pty import OsDetach\n"
        "seen = []\n"
        "OsDetach().handle_stop(seen.append)\n"
        "os.kill(os.getpid(), signal.SIGHUP)\n"
        "os.kill(os.getpid(), signal.SIGTERM)\n"
        "os.kill(os.getpid(), signal.SIGINT)\n"
        "print(seen)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30, check=False
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "['SIGTERM to the supervisor', 'SIGINT to the supervisor']"


# -- the fakes ------------------------------------------------------------------------------------


def test_the_fake_child_echoes_exits_and_records_what_it_was_given():
    pty = FakePty()
    s = pty.spawn(["prog", "arg"], cwd="/w", env={"A": "1"}, rows=7, cols=9)
    assert (s.argv, s.cwd, s.env, s.sizes) == (["prog", "arg"], "/w", {"A": "1"}, [(7, 9)])
    assert s.read(10) is None  # nothing printed yet
    assert s.write(b"hi\nexit 4\n") == 10
    assert s.read(100) == b"hi\r\nexit 4\r\n" and s.poll() == 4 and s.read(10) == b""
    assert s.write(b"late") == 0  # an ended child takes nothing


def test_the_fake_child_survives_what_it_ignores_and_dies_of_the_rest():
    s = FakePty().spawn(["p"], cwd=None, env={}, rows=1, cols=1)
    assert isinstance(s, FakePtySession)
    s.ignores.add(signal.SIGTERM)
    assert s.signal_group(signal.SIGTERM) and s.poll() is None
    assert s.signal_group(signal.SIGKILL) and s.poll() == -signal.SIGKILL
    assert s.signals == [signal.SIGTERM, signal.SIGKILL] and not s.signal_group(signal.SIGTERM)


def test_the_fake_child_can_stop_reading_and_its_unsupported_reason_refuses_a_spawn():
    s = FakePty().spawn(["p"], cwd=None, env={}, rows=1, cols=1)
    s.stall_input()
    assert s.write(b"x") == 0
    s.input_capacity = 0
    s.stall_input(False)
    s.input_capacity = 3
    assert s.write(b"abcdef") == 3
    broken = FakePty(reason="no ptys here")
    assert broken.unsupported() == "no ptys here"
    with pytest.raises(OSError):
        broken.spawn(["p"], cwd=None, env={}, rows=1, cols=1)
    with pytest.raises(ValueError):
        FakePty().spawn([], cwd=None, env={}, rows=1, cols=1)


def test_the_fake_terminal_and_detach_record_what_happens():
    t = FakeTerminal(tty=False)
    with t.interactive() as is_tty:
        assert is_tty is False
    assert t.raw_entered == 1 and t.size() is None
    with pytest.raises(BlockingIOError):
        t.read(1)  # a read with nothing typed would hang a real one
    t.close_input()
    assert t.read(1) == b""
    d = FakeDetach()
    assert d.detach() is True
    d.redirect(5)
    seen: list[str] = []
    d.handle_stop(seen.append)
    d.deliver_stop("go")
    assert d.calls == [("detach",), ("redirect", 5), ("handle_stop",)] and seen == ["go"]
    assert FakeDetach(parent=True).detach() is False
