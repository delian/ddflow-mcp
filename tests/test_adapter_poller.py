"""The `Poller` port: the same cases against `OsPoller` (real descriptors) and `FakePoller` (fake sources)."""

from __future__ import annotations

import os

import pytest

from ddflow.adapters import poller as PL
from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.duplex import FakeStream
from ddflow.adapters.fakes.poller import FakePoller
from ddflow.adapters.poller import READ, WRITE, OsPoller, Poller


class _Fd:
    def __init__(self, fd: int) -> None:
        self.fd = fd

    def fileno(self) -> int:
        return self.fd


def _rig(poller: Poller):
    """(a source that is readable once `make_ready` runs, `make_ready`, `cleanup`)."""
    if isinstance(poller, FakePoller):
        a, b = FakeStream.pair()
        return a, lambda: b.send(b"x"), lambda: None
    r, w = os.pipe()

    def cleanup() -> None:
        os.close(r)
        os.close(w)

    return _Fd(r), lambda: os.write(w, b"x"), cleanup


def poller_conformance(p: Poller) -> None:
    """What every Poller does, real or fake."""
    source, make_ready, cleanup = _rig(p)
    try:
        p.register(source, READ, "tag")
        assert p.wait(0.0) == []  # nothing ready: an empty answer, not a wait
        make_ready()
        assert p.wait(1.0) == [("tag", READ)]
        p.modify(source, READ, "other")  # the tag follows a modify
        assert p.wait(1.0) == [("other", READ)]
        p.unregister(source)
        assert p.wait(0.0) == []
        with pytest.raises(KeyError):
            p.unregister(source)
        with pytest.raises(KeyError):
            p.modify(source, READ, "x")
    finally:
        cleanup()
        p.close()


CONFORMANCE = {"Poller": {"real": lambda monkeypatch: OsPoller(), "cases": poller_conformance}}


def test_the_adapter_and_the_fake_satisfy_the_port():
    assert isinstance(OsPoller(), Poller) and isinstance(FakePoller(), Poller)
    assert FAKES["Poller"] is FakePoller
    assert (PL.READ, PL.WRITE) == (READ, WRITE) and READ != WRITE


def test_the_os_poller_reports_write_readiness_of_an_open_pipe():
    r, w = os.pipe()
    p = OsPoller()
    try:
        p.register(_Fd(w), WRITE, "w")
        assert p.wait(1.0) == [("w", WRITE)]
    finally:
        p.close()
        os.close(r)
        os.close(w)


def test_the_fake_asks_the_sources_and_never_waits_but_moves_the_clock():
    from ddflow.adapters.fakes.clock import FakeClock

    clock = FakeClock()
    p = FakePoller(clock)
    a, b = FakeStream.pair()
    p.register(a, READ | WRITE, "a")
    assert p.wait(5.0) == [("a", WRITE)]  # writable, not readable
    assert clock.slept == []  # something was ready: no time passed
    p.modify(a, READ, "a")
    assert p.wait(5.0) == []
    assert clock.slept == [5.0]  # nothing ready: the timeout elapsed, instantly
    b.send(b"hi")
    assert p.wait(5.0) == [("a", READ)]
    assert p.waits == [5.0, 5.0, 5.0]


def test_the_fake_is_never_ready_for_a_source_without_a_ready_method():
    p = FakePoller()
    p.register(_Fd(3), READ, "x")
    assert p.wait(0.0) == []
