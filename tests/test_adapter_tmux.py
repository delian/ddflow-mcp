"""The `Tmux` port: the default adapter against a real tmux on a throwaway socket, and the fake,
pass the same cases (CONFORMANCE, read by tests/test_ports_contract.py).

The real adapter only ever names its own unique `-L` socket, which the cases kill, so a person's tmux
server is never reached; with no tmux program the real half is skipped, not passed.
"""

from __future__ import annotations

import shutil
import uuid

import pytest

from ddflow.adapters import proc
from ddflow.adapters import tmux as T
from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.tmux import FakeTmux
from ddflow.adapters.tmux import Tmux, TmuxCli, TmuxResult


def tmux_conformance(t) -> None:
    sock = f"ddflow-test-{uuid.uuid4().hex[:10]}"

    def run(*a: str) -> TmuxResult:
        return t.run(sock, list(a), timeout_s=10)

    try:
        assert run("-V").ok
        assert not run("has-session", "-t", "=lane1").ok  # no server yet
        made = run("new-session", "-d", "-s", "lane1", "-x", "80", "-y", "24", "-P", "-F",
                   "#{pane_pid}", "--", "sleep", "60")  # fmt: skip
        assert made.ok and made.out.strip().isdigit()
        assert not run("new-session", "-d", "-s", "lane1", "--", "sleep", "60").ok  # a taken name
        assert run("has-session", "-t", "=lane1").ok
        assert not run("has-session", "-t", "=lane").ok  # `=` is an exact match, never a prefix
        assert "lane1" in run("list-sessions", "-F", "#{session_name}").out.split()
        assert not run("send-keys", "-t", "=nope:", "-l", "--", "x").ok
        assert run("kill-session", "-t", "=lane1").ok
        assert not run("has-session", "-t", "=lane1").ok
    finally:
        t.run(sock, ["kill-server"], timeout_s=10)


def _real(monkeypatch):
    if shutil.which("tmux") is None:
        pytest.skip("no tmux program on this machine")
    return TmuxCli()


CONFORMANCE = {"Tmux": {"real": _real, "cases": tmux_conformance}}


def test_the_adapter_and_the_fake_satisfy_the_port():
    assert isinstance(TmuxCli(), Tmux) and isinstance(FakeTmux(), Tmux)
    assert FAKES["Tmux"] is FakeTmux


def test_a_missing_program_is_unavailable_not_an_exception():
    got = TmuxCli(binary="no-such-tmux-program-xyz").run("s", ["-V"], timeout_s=1)
    assert not got.ok and got.available is False and got.code == 127


def test_the_scope_prefix_wraps_only_the_command_that_starts_a_server(monkeypatch):
    seen: list[list[str]] = []

    def capture(argv, timeout, **kw):
        seen.append(argv)
        return proc.Captured(0, "", "")

    monkeypatch.setattr(proc, "capture", capture)
    monkeypatch.setattr(T.shutil, "which", lambda b: "/usr/bin/" + b)
    cli = TmuxCli("tmux", scope=("run-in-scope", "--user"))
    cli.run("sock", ["new-session", "-d"], timeout_s=1)
    cli.run("sock", ["has-session", "-t", "=a"], timeout_s=1)
    assert seen[0][:3] == ["run-in-scope", "--user", "tmux"] and seen[0][3:5] == ["-L", "sock"]
    assert seen[1] == ["tmux", "-L", "sock", "has-session", "-t", "=a"]


def test_a_timeout_is_a_failed_result_that_is_still_available(monkeypatch):
    import subprocess

    monkeypatch.setattr(
        proc,
        "capture",
        lambda argv, timeout, **kw: proc.Captured(error=subprocess.TimeoutExpired(argv, timeout)),
    )
    monkeypatch.setattr(T.shutil, "which", lambda b: "/usr/bin/tmux")
    got = TmuxCli().run("s", ["has-session"], timeout_s=2)
    assert not got.ok and got.available and got.code == 124 and "timed out" in got.err


def test_a_call_without_a_socket_is_refused_before_tmux_runs():
    got = TmuxCli().run("", ["ls"], timeout_s=1)
    assert got.code == 2 and got.available
