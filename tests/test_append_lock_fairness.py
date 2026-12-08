"""CM-append-lock-fairness: the append lock serves waiters first in, first out, drops a dead
waiter's ticket, names a live holder, and a crashed holder releases. No real sleeping: the
clock is a FakeClock whose sleep only yields the CPU."""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import threading
from pathlib import Path

import pytest

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.infra import fsio
from ddflow.infra.log import _ticket as T


class YieldClock(FakeClock):
    """FakeClock for threads: sleeping advances fake time and hands the CPU to another thread."""

    def sleep(self, seconds: float) -> None:
        super().sleep(seconds)
        os.sched_yield()


def _until(pred, limit: int = 200000) -> None:
    for _ in range(limit):
        if pred():
            return
        os.sched_yield()
    raise AssertionError("condition never held")


def test_waiters_are_served_in_arrival_order(tmp_path: Path):
    lock = tmp_path / "events.lock"
    clock = YieldClock()
    order: list[int] = []
    n = 6

    def waiter(i: int) -> None:
        with T.fair_lock(lock, 1e9, clock=clock):
            order.append(i)

    threads = []
    with fsio.file_lock(lock, 0):
        for i in range(n):
            t = threading.Thread(target=waiter, args=(i,), daemon=True)
            t.start()
            threads.append(t)
            _until(lambda i=i: T.queue_length(lock) == i + 1)  # ticket taken: arrival fixed
    for t in threads:
        t.join(30)
        assert not t.is_alive()
    assert order == list(range(n))
    assert T.queue_length(lock) == 0


def test_a_dead_waiters_ticket_is_skipped(tmp_path: Path):
    lock = tmp_path / "events.lock"
    q = T.queue_dir(lock)
    q.mkdir(parents=True)
    ghost = q / f"{1:020d}-999999-dead.ticket"  # older than any real one, no owner holds it
    ghost.write_text(json.dumps({"pid": 999999, "start": "1"}))
    with fsio.file_lock(lock, 0):
        pass
    with T.fair_lock(lock, 5, clock=FakeClock()):
        assert not ghost.exists()


def test_a_live_older_ticket_is_waited_for(tmp_path: Path):
    lock = tmp_path / "events.lock"
    clock = FakeClock()
    with T.Ticket(T.queue_dir(lock)):  # an older, live waiter
        with pytest.raises(fsio.LockTimeout):
            with T.fair_lock(lock, 1.0, clock=clock):
                raise AssertionError("jumped the line")
    assert clock.slept  # it waited on the (fake) clock, it did not spin
    assert T.queue_length(lock) == 0  # and its own ticket is gone


def test_timeout_is_bounded_by_the_clock_and_cleans_up(tmp_path: Path):
    lock = tmp_path / "events.lock"
    clock = FakeClock()
    t0 = clock.monotonic()
    with fsio.file_lock(lock, 0):
        with pytest.raises(fsio.LockTimeout):
            with T.fair_lock(lock, 2.0, poll_s=0.5, clock=clock):
                pass
    assert 2.0 <= clock.monotonic() - t0 <= 2.5
    assert T.queue_length(lock) == 0


def test_holder_is_named_while_held_and_cleared_after(tmp_path: Path, monkeypatch):
    lock = tmp_path / "events.lock"
    monkeypatch.setenv("DDFLOW_AGENT", "lane-x")
    with T.fair_lock(lock, 5, clock=FakeClock()):
        note = T.holder(lock)
        assert note and note["pid"] == os.getpid()
        assert "agent lane-x" in T.holder_text(lock)
        assert "held" in T.holder_text(lock)
    assert T.holder(lock) is None


def test_a_dead_or_reused_pid_note_is_ignored(tmp_path: Path):
    lock = tmp_path / "events.lock"
    note = T.note_path(lock)
    note.parent.mkdir(parents=True)
    note.write_text(json.dumps({"pid": os.getpid(), "start": "1", "at": 0}))  # our pid, wrong start
    if T.proc_start(os.getpid()):
        assert T.holder(lock) is None
    note.write_text(json.dumps({"pid": 2**22 + 12345, "start": "", "at": 0}))
    assert T.holder(lock) is None


def _crash_holder(lock: str, ready) -> None:
    with T.fair_lock(Path(lock), 5):
        ready.set()
        os._exit(0)  # dies holding the lock, ticket machinery un-run


def test_a_holder_crash_releases(tmp_path: Path):
    lock = tmp_path / "events.lock"
    ready = mp.Event()
    p = mp.Process(target=_crash_holder, args=(str(lock), ready))
    p.start()
    assert ready.wait(10)
    p.join(10)
    with T.fair_lock(lock, 5, clock=FakeClock()):  # the kernel dropped the flock
        assert T.holder(lock)["pid"] == os.getpid()  # a dead holder's note is replaced


def _bump(lock: str, counter: str, k: int) -> None:
    for _ in range(k):
        with T.fair_lock(Path(lock), 60):
            c = Path(counter)
            c.write_text(str(int(c.read_text() or 0) + 1))


def test_concurrent_processes_exclude_each_other(tmp_path: Path):
    lock, counter = tmp_path / "events.lock", tmp_path / "n"
    counter.write_text("0")
    procs = [mp.Process(target=_bump, args=(str(lock), str(counter), 25)) for _ in range(4)]
    for p in procs:
        p.start()
    try:
        for p in procs:
            p.join(120)
            assert p.exitcode == 0
    finally:
        for p in procs:
            if p.is_alive():
                p.terminate()
    assert counter.read_text() == "100"
    assert T.queue_length(lock) == 0


# -- through the real append lock (`_flock`) ----------------------------------------------

from ddflow.infra.log import _flock  # noqa: E402
from ddflow.infra.log._lock import AppendLockTimeout  # noqa: E402


def test_flock_serves_threads_in_arrival_order(tmp_path: Path):
    lock = tmp_path / "events.lock"
    order: list[int] = []

    def waiter(i: int) -> None:
        with _flock(lock, 60):
            order.append(i)

    threads = []
    with _flock(lock, 5):
        for i in range(5):
            t = threading.Thread(target=waiter, args=(i,), daemon=True)
            t.start()
            threads.append(t)
            _until(lambda i=i: T.queue_length(lock) == i + 1)
    for t in threads:
        t.join(30)
    assert order == list(range(5))


HOLDER_PROC = """
import sys
from pathlib import Path
from ddflow.infra.log import _flock
with _flock(Path(sys.argv[1]), 5):
    print("held", flush=True)
    sys.stdin.readline()
"""


@pytest.fixture
def holder_process(tmp_path: Path, monkeypatch):
    """A SEPARATE process holding the append lock as agent `lane-holder`, while this one is
    `lane-waiter`: a message that names the waiter's own identity cannot pass for the holder's."""
    import subprocess
    import sys

    lock = tmp_path / "events.lock"
    monkeypatch.setenv("DDFLOW_AGENT", "lane-waiter")
    env = {**os.environ, "DDFLOW_AGENT": "lane-holder"}
    p = subprocess.Popen(
        [sys.executable, "-c", HOLDER_PROC, str(lock)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert p.stdout.readline().strip() == "held"
        yield lock, p
    finally:
        p.stdin.close()
        p.wait(10)


def test_flock_timeout_names_holder_agent_command_and_queue(holder_process):
    lock, p = holder_process
    with T.Ticket(T.queue_dir(lock)):  # one more waiter in line
        with pytest.raises(AppendLockTimeout) as e:
            with _flock(lock, 0.2):
                pass
    msg = str(e.value)
    assert "agent lane-holder" in msg and "lane-waiter" not in msg
    assert f"pid {p.pid}" in msg
    assert "held " in msg
    assert "1 waiting in line" in msg


def test_stderr_notice_names_the_holder_not_the_waiter(holder_process, monkeypatch, capsys):
    lock, p = holder_process
    monkeypatch.setattr(T, "CLOCK", YieldClock())
    with pytest.raises(AppendLockTimeout):
        with _flock(lock, 20, notice_s=0.001):  # the fake clock runs 20 s of waiting at once
            pass
    err = capsys.readouterr().err
    assert err.count("waiting for the events lock") == 1
    assert "agent lane-holder" in err and "lane-waiter" not in err
    assert f"pid {p.pid}" in err


def test_the_head_polls_fast_and_the_rest_at_the_normal_pace(tmp_path: Path):
    lock = tmp_path / "events.lock"
    head, rest = FakeClock(), FakeClock()
    with fsio.file_lock(lock, 0):
        with pytest.raises(fsio.LockTimeout):
            with T.fair_lock(lock, 0.5, poll_s=0.02, clock=head):
                pass
    with T.Ticket(T.queue_dir(lock)):  # someone older is in line
        with pytest.raises(fsio.LockTimeout):
            with T.fair_lock(lock, 0.5, poll_s=0.02, clock=rest):
                pass
    assert len(head.slept) > 3 and len(rest.slept) > 3
    assert head.slept and all(abs(x - 0.005) < 1e-6 for x in head.slept[:-1])
    assert rest.slept and all(abs(x - 0.02) < 1e-6 for x in rest.slept[:-1])


def test_a_ticket_being_made_holds_the_line(tmp_path: Path):
    lock = tmp_path / "events.lock"
    q = T.queue_dir(lock)
    q.mkdir(parents=True)
    pending = q / f".{1:020d}-1-aa.ticket.new"  # an older waiter, mid-way to its ticket
    with fsio.file_lock(pending, 0):
        assert T.in_line(q)
        with pytest.raises(fsio.LockTimeout):
            with T.fair_lock(lock, 0.1, clock=FakeClock()):
                raise AssertionError("passed a waiter that was making its ticket")
    assert T.in_line(q)  # just created, even unlocked: its creator may be about to lock it
    os.utime(pending, (1.0, 1.0))  # its creator died without finishing, long ago
    assert not T.in_line(q)
    with T.fair_lock(lock, 1, clock=FakeClock()):
        pass


def test_a_note_without_a_timestamp_does_not_break_the_message(tmp_path: Path):
    lock = tmp_path / "events.lock"
    note = T.note_path(lock)
    note.parent.mkdir(parents=True)
    note.write_text(
        json.dumps({"pid": os.getpid(), "start": T.proc_start(os.getpid()), "agent": "a"})
    )
    assert T.holder_text(lock) == "agent a"


def test_an_unreadable_proc_entry_falls_back_to_the_pid_test(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(T, "proc_start", lambda pid: "")  # hidepid: alive but unreadable
    assert T._alive(os.getpid(), "12345")
    assert not T._alive(2**22 + 999, "12345")


def test_arrivals_are_stamped_in_order_even_when_the_clock_steps_back(tmp_path: Path, monkeypatch):
    q = T.queue_dir(tmp_path / "events.lock")
    clock = FakeClock()
    monkeypatch.setattr(T, "CLOCK", clock)
    first = T.Ticket(q).__enter__()
    clock.jump_wall(-3600)  # the wall clock steps back an hour
    second = T.Ticket(q).__enter__()
    assert first.path.name < second.path.name
    assert second.ahead() == 1 and first.ahead() == 0
    second.__exit__(None, None, None)
    first.__exit__(None, None, None)


def test_a_future_dated_pending_file_does_not_hold_the_line(tmp_path: Path):
    q = T.queue_dir(tmp_path / "events.lock")
    q.mkdir(parents=True)
    ghost = q / f".{1:020d}-1-aa.ticket.new"
    ghost.write_text("{}")
    future = T.CLOCK.wall() + 3600
    os.utime(ghost, (future, future))
    assert not T.in_line(q)


def test_the_floor_and_the_line_check_scan_hidden_tickets_first(tmp_path: Path, monkeypatch):
    """A ticket moves hidden -> visible between two directory reads; reading hidden first can
    never miss it, reading visible first can."""
    q = T.queue_dir(tmp_path / "events.lock")
    calls: list[str] = []
    real = T._entries

    def spy(queue, suffix):
        calls.append(suffix)
        return real(queue, suffix)

    monkeypatch.setattr(T, "_entries", spy)
    real_tickets = T._tickets
    monkeypatch.setattr(T, "_tickets", lambda queue: calls.append(".ticket") or real_tickets(queue))
    with T.Ticket(q):
        pass
    assert calls.index(".new") < calls.index(".ticket")
    calls.clear()
    T.in_line(q)
    assert calls.index(".new") < calls.index(".ticket")
