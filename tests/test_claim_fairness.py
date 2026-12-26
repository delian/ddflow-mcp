"""Claims on a contended file are served first come, first served.

A claim refused for a glob overlap used to have no queue: whoever polled first after the
release took the file, and a hot one starved its longest waiter for hours. A live `wait`
(or a refused claim that is asked again) is now a place in line, and a younger or
unqueued claim of an overlapping file is refused as 'reserved for <waiter>' while that
waiter could claim. Dead, lapsed, self and disjoint waiters never block.
"""

from __future__ import annotations

import itertools
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from conftest import run_cli

from ddflow.api import lifecycle as A
from ddflow.core import outcome as O
from ddflow.services import waits as WT

HOLDER, B, C = "agent-a", "agent-b", "agent-c"
#: How long a process that has only to end may take on a busy host (the suite's own limit is above it).
PROCESS_S = 180


@pytest.fixture
def proj(repo: Path) -> Path:
    """A holds `hot` on src/mcp.py; B's TB and C's TC both write it; TD is disjoint."""
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "HOT", "--title", "HOT fixture", "--globs", "src/mcp.py")
    run_cli(repo, "task", "add", "TB", "--title", "TB fixture", "--globs", "src/mcp.py")
    run_cli(repo, "task", "add", "TC", "--title", "TC fixture", "--globs", "src/mcp.py")
    run_cli(repo, "task", "add", "TD", "--title", "TD fixture", "--globs", "src/other.py")
    out = A.claim(repo, "HOT", no_worktree=True, agent=HOLDER)
    assert out.ok, out.reason
    return repo


def _queue(repo: Path, agent: str, item: str, since: float, **kw) -> None:
    """Register ``agent`` as a live waiter for ``item`` since ``since`` (this process's
    pid: alive for as long as the test runs)."""
    WT.register(
        repo,
        WT.Waiter(
            agent=agent,
            item=item,
            waiting_on=["HOT"],
            since=since,
            until=time.time() + 600,
            **kw,
        ),
    )


def _dead_pid() -> int:
    """A pid no process can have (above any pid_max), so it can never be recycled."""
    return 2**31 - 2


def _claim(repo: Path, item: str, agent: str) -> O.Outcome:
    return A.claim(repo, item, no_worktree=True, agent=agent)


def test_the_oldest_waiter_gets_the_freed_file_not_the_first_to_poll(proj):
    now = time.time()
    _queue(proj, B, "TB", now - 120)  # B registers waiting from t0
    _queue(proj, C, "TC", now - 60)  # C registers at t1
    assert A.release(proj, "HOT", agent=HOLDER).ok

    refused = _claim(proj, "TC", C)  # C polls first after the release
    assert refused.exit == O.REFUSED, refused.reason
    assert f"reserved for {B}" in refused.reason
    assert "waiting since" in refused.reason
    assert "waiter_reservation_s" in refused.reason

    assert _claim(proj, "TB", B).ok  # B takes it
    assert _claim(proj, "TC", C).exit == O.REFUSED  # now genuinely held
    assert A.release(proj, "TB", agent=B).ok
    assert _claim(proj, "TC", C).ok  # and C's turn comes


def test_an_unqueued_claimant_does_not_jump_the_line(proj):
    _queue(proj, B, "TB", time.time() - 30)
    assert A.release(proj, "HOT", agent=HOLDER).ok
    out = _claim(proj, "TC", "agent-newcomer")
    assert out.exit == O.REFUSED and f"reserved for {B}" in out.reason


def test_a_dead_waiter_never_blocks(proj):
    _queue(proj, B, "TB", time.time() - 120, pid=_dead_pid())
    assert A.release(proj, "HOT", agent=HOLDER).ok
    assert _claim(proj, "TC", C).ok


def test_a_waiter_past_its_deadline_never_blocks(proj):
    WT.register(
        proj,
        WT.Waiter(agent=B, item="TB", waiting_on=["HOT"], since=1.0, until=time.time() - 1),
    )
    assert A.release(proj, "HOT", agent=HOLDER).ok
    assert _claim(proj, "TC", C).ok


def test_the_reservation_lapses_after_the_window(proj):
    p = _wait_until_woken(proj, B, "TB")
    assert A.release(proj, "HOT", agent=HOLDER).ok
    p.wait(PROCESS_S)
    assert _claim(proj, "TC", C).exit == O.REFUSED, "inside the window the place is kept"
    (kept,) = [w for w in WT.live_waiters(proj) if w.agent == B]
    assert 0 < kept.until - time.time() <= 300, "the window is [lease].waiter_reservation_s"
    WT.mark_woken(kept, -1)  # the window has run out
    assert _claim(proj, "TC", C).ok, "the waiter did not come back: its place lapsed"


def test_the_waiters_own_claim_passes_and_spends_the_place(proj):
    _queue(proj, B, "TB", time.time() - 30)
    assert A.release(proj, "HOT", agent=HOLDER).ok
    assert _claim(proj, "TB", B).ok
    assert _claim(proj, "TB", B).ok, "re-claiming its own live lease is a renewal"
    assert [w for w in WT.live_waiters(proj) if w.agent == B] == []


def test_waiters_on_disjoint_files_never_block_each_other(proj):
    _queue(proj, B, "TB", time.time() - 120)  # B needs src/mcp.py
    _queue(proj, "agent-d", "TD", time.time() - 500)  # D, older still, needs src/other.py
    assert A.release(proj, "HOT", agent=HOLDER).ok
    # Both waiters could claim now. C wants mcp.py: only B stands ahead of it, not D.
    out = _claim(proj, "TC", C)
    assert f"reserved for {B}" in out.reason and "agent-d" not in out.reason
    # And a claimant of other.py is held for D, not for B.
    out = _claim(proj, "TD", "agent-e")
    assert "reserved for agent-d" in out.reason and B not in out.reason


def test_a_waiter_held_back_by_an_older_one_reserves_nothing(proj):
    """B is first for TB; TX needs a file TB also needs. TX's waiter is behind B, so a
    claimant of an unrelated-to-B file that overlaps only TX is not held for it."""
    run_cli(proj, "task", "add", "TX", "--title", "TX fixture", "--globs", "src/mcp.py,src/x.py")
    run_cli(proj, "task", "add", "TY", "--title", "TY fixture", "--globs", "src/x.py")
    _queue(proj, B, "TB", time.time() - 300)  # first, needs mcp.py
    _queue(proj, "agent-x", "TX", time.time() - 200)  # behind B: overlaps TB on mcp.py
    assert A.release(proj, "HOT", agent=HOLDER).ok
    # TY shares only x.py with TX, and TX cannot be claimed while B is ahead of it.
    assert _claim(proj, "TY", C).ok


def test_a_waiter_still_behind_another_holder_reserves_nothing(proj):
    # B needs TB's files AND is blocked by another lease on them held by someone else:
    # the file freeing does not make B claimable, so C is not made to wait for B.
    run_cli(proj, "task", "add", "HOT2", "--title", "HOT2 fixture", "--globs", "src/mcp.py")
    _queue(proj, B, "TB", time.time() - 120)
    # HOT stays held by A: nothing is free, so C is simply blocked by the lease.
    out = _claim(proj, "TC", C)
    assert out.exit == O.REFUSED and "reserved" not in out.reason


def test_a_refused_claim_asked_again_keeps_its_place_without_typing_wait(proj):
    assert _claim(proj, "TC", C).exit == O.REFUSED  # first ask: pending, reserves nothing
    assert _claim(proj, "TC", C).exit == O.REFUSED  # second ask: a real place
    assert [(w.agent, w.item, w.asks) for w in WT.live_waiters(proj)] == [(C, "TC", 2)]
    assert A.release(proj, "HOT", agent=HOLDER).ok
    out = _claim(proj, "TB", B)  # B never queued, and C was asking first
    assert out.exit == O.REFUSED and f"reserved for {C}" in out.reason
    assert _claim(proj, "TC", C).ok


def test_one_refused_claim_holds_nothing_for_anyone(proj):
    """An agent refused once that takes the offered alternative never comes back: it must
    not hide the item from `next` or block the owner re-claiming it (the slow scenarios)."""
    assert _claim(proj, "TC", C).exit == O.REFUSED
    assert A.release(proj, "HOT", agent=HOLDER).ok
    # HOT, TB and TC share a file, so one of them is offered and the others wait behind it
    # ("offered in this plan"): what must NOT appear is a reservation for the refused agent.
    out = A.next_(proj, agent="anonymous")
    why = {b["item"]: b["detail"] for b in out.data["blocked"]}
    assert "TC" in why and "offered in this plan" in why["TC"] and "reserved" not in why["TC"]
    assert _claim(proj, "TB", B).ok
    assert A.release(proj, "TB", agent=B).ok
    assert _claim(proj, "TC", "agent-owner").ok


def test_next_does_not_offer_what_is_reserved_for_someone_else(proj):
    _queue(proj, B, "TB", time.time() - 120)
    assert A.release(proj, "HOT", agent=HOLDER).ok
    out = A.next_(proj, agent=C)
    offered = [i["id"] for i in out.data["ready"]]
    assert "TC" not in offered and "TB" not in offered
    held = [b for b in out.data["blocked"] if "TC" in str(b)]
    assert held and "reserved for" in str(held)
    assert "TD" in offered


def test_wait_for_a_reserved_item_stays_blocked_and_names_the_waiter(proj):
    _queue(proj, B, "TB", time.time() - 120)
    assert A.release(proj, "HOT", agent=HOLDER).ok
    out = A.wait(proj, item="TC", timeout_s=0, agent=C)
    assert out.exit == O.NOTHING and f"reserved for {B}" in out.reason


def test_the_knob_zero_turns_the_queue_off(proj):
    (proj / ".ddflow" / "config.toml").write_text("[lease]\nwaiter_reservation_s = 0\n")
    _queue(proj, B, "TB", time.time() - 120)
    assert A.release(proj, "HOT", agent=HOLDER).ok
    assert _claim(proj, "TC", C).ok


def test_the_holder_is_told_in_its_brief_who_waits_on_it(proj):
    _queue(proj, B, "TB", time.time() - 120)
    text = A.brief(proj, agent=HOLDER).data["text"]
    assert "Waiting on you" in text and B in text and "TB" in text


def _wait_until_woken(repo: Path, agent: str, item: str, window: int = 0) -> subprocess.Popen:
    """Start a real `wait` for ``item`` in ANOTHER process and return once it is registered:
    the process exits when it wakes, so its pid is dead by the time the claims run."""
    code = (
        "import sys; from ddflow.api import lifecycle as A; "
        "A.wait(sys.argv[1], item=sys.argv[2], timeout_s=60, poll_s=0.05, agent=sys.argv[3])"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    env.pop("DDFLOW_AGENT", None)
    p = subprocess.Popen([sys.executable, "-c", code, str(repo), item, agent], env=env)
    # no deadline here: the process ends by itself (timeout_s above), and only its start depends on
    # the host, so it is waited for as long as it lives
    while p.poll() is None and not WT.live_waiters(repo):
        time.sleep(0.05)
    assert WT.live_waiters(repo), "the wait never registered"
    return p


def test_a_wait_that_starts_slowly_is_waited_for(proj, monkeypatch):
    """B1d40e4f093: a busy host needed more than 20 s to start the process, and the tests failed on
    their own clock. Every look at the clock is 30 s later here."""
    later = itertools.count(time.time(), 30)
    slow = SimpleNamespace(time=lambda: next(later), sleep=time.sleep)
    monkeypatch.setattr(sys.modules[__name__], "time", slow)
    p = _wait_until_woken(proj, B, "TB")
    monkeypatch.undo()
    assert A.release(proj, "HOT", agent=HOLDER).ok
    p.wait(PROCESS_S)


def test_a_wait_that_ends_before_it_registers_is_no_endless_wait(proj):
    with pytest.raises(AssertionError, match="never registered"):
        _wait_until_woken(proj, B, "NO-SUCH-ITEM")


def test_a_woken_wait_keeps_its_place_after_its_process_is_gone(proj):
    p = _wait_until_woken(proj, B, "TB")
    assert A.release(proj, "HOT", agent=HOLDER).ok
    p.wait(PROCESS_S)
    assert not WT._pid_alive(p.pid), "the waiting process must be gone for this to mean anything"
    kept = WT.live_waiters(proj)
    assert [(w.agent, w.item, w.woken) for w in kept] == [(B, "TB", True)]
    assert _claim(proj, "TC", C).exit == O.REFUSED
    assert _claim(proj, "TB", B).ok
    assert [w for w in WT.live_waiters(proj) if w.agent == B] == [], "claiming spends the place"


def test_a_registration_from_before_the_woken_field_still_reserves(proj):
    import json

    _queue(proj, B, "TB", time.time() - 120)
    f = next((proj / ".ddflow" / "local" / "waits").glob("*.json"))
    body = json.loads(f.read_text())
    body.pop("woken")
    f.write_text(json.dumps(body))
    assert A.release(proj, "HOT", agent=HOLDER).ok
    assert f"reserved for {B}" in _claim(proj, "TC", C).reason


def test_places_in_line_that_sanitise_alike_stay_apart(proj):
    a, b = WT._queue_path(proj, "a/b", "TB"), WT._queue_path(proj, "a_b", "TB")
    assert a != b


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_an_unwritable_registry_never_fails_the_refusal(proj):
    waits = proj / ".ddflow" / "local" / "waits"
    waits.mkdir(parents=True, exist_ok=True)
    waits.chmod(0o500)
    try:
        out = _claim(proj, "TC", C)  # refused by A's lease; joining the line cannot be written
    finally:
        waits.chmod(0o700)
    assert out.exit == O.REFUSED


def test_next_backfills_the_slot_a_reserved_item_gives_up(proj):
    """With one free slot the plan offers only the top item; if that one is reserved for
    a waiter, the slot goes to the next claimable item rather than to nothing (exit 2
    reads as "phase done" to a driver)."""
    (proj / ".ddflow" / "config.toml").write_text("[schedule]\nmax_parallel_tasks = 1\n")
    _queue(proj, B, "TB", time.time() - 120)
    assert A.release(proj, "HOT", agent=HOLDER).ok
    out = A.next_(proj, agent=C)
    assert out.exit == O.OK, out.reason
    offered = [i["id"] for i in out.data["ready"]]
    assert offered == ["TD"], offered


def test_wait_for_anything_agrees_with_next_when_a_slot_is_freed(proj):
    (proj / ".ddflow" / "config.toml").write_text("[schedule]\nmax_parallel_tasks = 1\n")
    _queue(proj, B, "TB", time.time() - 120)
    assert A.release(proj, "HOT", agent=HOLDER).ok
    out = A.wait(proj, timeout_s=0, agent=C)
    assert out.exit == O.OK and out.data["ready"] == ["TD"], out.data


def test_a_refusal_while_woken_renews_the_same_place(proj):
    p = _wait_until_woken(proj, B, "TB")
    assert A.release(proj, "HOT", agent=HOLDER).ok
    p.wait(PROCESS_S)
    (before,) = WT.live_waiters(proj)
    WT.queue(proj, B, "TB", waiting_on=["X"], reason="again", window_s=900)
    (after,) = WT.live_waiters(proj)  # still ONE place, and it is the original one
    assert after.since == before.since and after.until > before.until
    assert after.path == before.path


def test_a_woken_registration_without_a_deadline_does_not_live_forever():
    assert not WT.Waiter(agent="x", item="T", woken=True, until=0.0).live(1e12)


def test_an_item_id_that_is_not_valid_utf8_still_gets_a_place_path(proj):
    assert WT._queue_path(proj, B, "T\udcff") != WT._queue_path(proj, B, "T")


def test_a_wait_after_a_refused_claim_carries_the_older_place(proj):
    first = _claim(proj, "TC", C)  # refused by A's lease: C joins the line
    assert first.exit == O.REFUSED
    (queued,) = WT.live_waiters(proj)
    out = A.wait(proj, item="TC", timeout_s=0.3, poll_s=0.05, agent=C)
    assert out.exit == O.NOTHING  # the deadline passed: still blocked
    (kept,) = WT.live_waiters(proj)  # one place, still the first refusal's, for the window
    assert (kept.agent, kept.item, kept.since) == (C, "TC", queued.since)


def test_a_registration_with_a_non_finite_time_is_not_read(proj):
    _queue(proj, B, "TB", time.time() - 120)
    f = next((proj / ".ddflow" / "local" / "waits").glob("*.json"))
    f.write_text(
        f.read_text().replace(f.read_text().split('"since": ')[1].split(",")[0], "Infinity")
    )
    assert WT.live_waiters(proj) == []


def test_a_registration_with_a_huge_integer_time_is_skipped_not_fatal(proj):

    _queue(proj, B, "TB", time.time() - 120)
    f = next((proj / ".ddflow" / "local" / "waits").glob("*.json"))
    f.write_text(
        f.read_text().replace(f.read_text().split('"since": ')[1].split(",")[0], "1" + "0" * 400)
    )
    assert WT.live_waiters(proj) == []
    assert _claim(proj, "TC", C).exit == O.REFUSED  # refused by A's lease, not a crash


def test_a_single_refusal_is_not_reported_to_the_holder_as_a_waiter(proj):
    assert _claim(proj, "TC", C).exit == O.REFUSED
    assert WT.waiting_on(proj, "HOT") == []
    assert _claim(proj, "TC", C).exit == O.REFUSED
    assert [w["agent"] for w in WT.waiting_on(proj, "HOT")] == [C]
