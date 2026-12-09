"""Bd7bb244b65: the claiming control session is bound to the claim when the claim is made.

fix-Bb065a37591 lets a tree-default name leave a live claim only from the control session
that made it, read from `lane.owned`. That record was appended AFTER the lease, by a separate
step, and never for a claimer under no visible control session. In the gap, and for good in
the second case, the lane had no owner on record and a same-name process was taken for the
holder.

Now the owner record is appended under the same hold of the log's append lock as the lease
(nothing can be decided between them: `stop` and `pause` decide under that lock), and a caller
that HAS a visible control session is not the claimer of a lane with no owner on record: had
that session claimed, the claim would say so. A claimer under no visible session still gets
no owner record, so two session-less callers under one tree-default name stay
indistinguishable, as before: there is no fact to tell them apart with.
"""

from __future__ import annotations

import contextlib
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import make_event as _make_event

from ddflow.api import lifecycle as A
from ddflow.api.lifecycle import leaving as P
from ddflow.core.model import fold
from ddflow.infra import procowner as PO
from ddflow.infra.log import EventLog
from ddflow.infra.log import _eventlog as EL
from ddflow.services import leases as L
from ddflow.services.lanes import owner as OW

NOTE = "leaving"


def session(name: str, pid: int) -> PO.Instance:
    return PO.Instance(session=name, boot_id="boot-1", pidns="ns", host="h", pid=pid, start="1")


HOLDER, REVIEWER = session("holder-session", 100), session("reviewer-session", 200)


def as_session(monkeypatch, who: PO.Instance | None) -> None:
    monkeypatch.setattr(OW, "current_instance", lambda cfg: who)


def _item(repo, item="T1"):
    return fold(EventLog(repo).read_all(), strict=False).items[item]


@pytest.fixture
def where(repo, monkeypatch) -> Path:
    """T1 with a worktree, unclaimed, the shell standing in the tree with no --agent."""
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    assert run_cli(repo, "init")[0] == 0
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt"], check=True)
    assert run_cli(repo, "task", "add", "T1", "--title", "T1", "--globs", "a.py")[0] == 0
    seeded = A.claim(repo, "T1", agent="seed")
    assert seeded.exit == 0, seeded.reason
    tree = Path(seeded.data["worktree"])
    assert A.release(repo, "T1", agent="seed").exit == 0
    monkeypatch.chdir(tree)
    return tree


def test_the_owner_record_is_appended_under_the_same_lock_hold_as_the_lease(
    repo, where, monkeypatch
):
    """The gap itself: the lease and its owner record share ONE hold of the append lock, so no
    decision made under that lock (stop, pause) ever sees a lease without its owner."""
    as_session(monkeypatch, HOLDER)
    holds = [0]
    real_flock = EL._flock

    @contextlib.contextmanager
    def counting(path, timeout, *more, **kw):
        holds[0] += 1  # one more outermost hold of the lock
        with real_flock(path, timeout, *more, **kw) as got:
            yield got

    monkeypatch.setattr(EL, "_flock", counting)
    seen: list[tuple[str, int]] = []
    real_append = EventLog.append

    def spy(self, kind, *a, **kw):
        if kind in ("lease.acquired", OW.KIND):
            seen.append((kind, holds[0]))
        return real_append(self, kind, *a, **kw)

    monkeypatch.setattr(EventLog, "append", spy)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    assert [k for k, _ in seen] == ["lease.acquired", OW.KIND], seen
    assert seen[0][1] == seen[1][1], f"two separate holds of the lock: {seen}"


def test_a_refused_claim_records_no_owner(repo, where, monkeypatch):
    """Owner-first would let a refused claim take the name's ownership: it must not."""
    as_session(monkeypatch, HOLDER)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    holder = _item(repo).lease.holder
    assert run_cli(repo, "task", "add", "T2", "--title", "T2", "--globs", "b.py")[0] == 0
    assert A.claim(repo, "T2", agent="alice", no_worktree=True).exit == 0
    as_session(monkeypatch, REVIEWER)
    out = A.claim(repo, "T2", agent="", called_from=where, no_worktree=True)  # alice holds it
    assert out.exit == 3, out.reason
    assert OW.latest(EventLog(repo).read_all())[holder].session == "holder-session"


def test_reclaiming_from_a_new_session_rebinds_the_owner_with_the_renewal(repo, where, monkeypatch):
    as_session(monkeypatch, HOLDER)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    holder = _item(repo).lease.holder
    as_session(monkeypatch, REVIEWER)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    rec = OW.latest(EventLog(repo).read_all())[holder]
    assert (rec.session, rec.epoch) == ("reviewer-session", 2)


# -- a claimer under no visible control session ------------------------------------------------


def test_a_claim_under_no_visible_session_records_no_owner(repo, where, monkeypatch):
    as_session(monkeypatch, None)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    assert _item(repo).lease.holder not in OW.latest(EventLog(repo).read_all())


def test_a_caller_with_a_visible_session_is_not_a_session_less_claimer(repo, where, monkeypatch):
    """The second half of the hole: no owner on record used to mean anyone of that name."""
    as_session(monkeypatch, None)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    holder = _item(repo).lease.holder
    as_session(monkeypatch, REVIEWER)
    out = P.stop(repo, agent="", called_from=where)
    assert not out.data.get("paused"), out.data
    assert "no control session" in out.reason and "claim T1" in out.reason, out.reason
    out = A.pause(repo, "T1", note=NOTE, agent="", called_from=where)
    assert out.exit == 3 and "no control session" in out.reason, out.reason
    assert _item(repo).lease.holder == holder and not _item(repo).paused


def test_a_session_that_owned_the_name_before_is_not_the_claimer_of_a_later_session_less_claim(
    repo, where, monkeypatch
):
    """Recording on (the default): S claimed and released; a session-less process claims the
    item afterwards. S's owner record is older than that lease: it is not this claim's."""
    as_session(monkeypatch, HOLDER)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    assert A.release(repo, "T1", agent="").exit == 0
    as_session(monkeypatch, None)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    holder = _item(repo).lease.holder
    as_session(monkeypatch, HOLDER)
    assert not P.stop(repo, agent="", called_from=where).data.get("paused")
    assert A.pause(repo, "T1", note=NOTE, agent="", called_from=where).exit == 3
    assert _item(repo).lease.holder == holder and not _item(repo).paused


def test_a_session_holding_one_item_is_not_the_claimer_of_another_sessions_later_item(
    repo, where, monkeypatch
):
    """Two claims under one tree-default name: the session that owns the name through item X
    is not the claimer of item Y, claimed later by a session-less process (B77ddbe67ec)."""
    as_session(monkeypatch, HOLDER)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    assert run_cli(repo, "task", "add", "T2", "--title", "T2", "--globs", "b.py")[0] == 0
    as_session(monkeypatch, None)
    assert A.claim(repo, "T2", agent="", called_from=where, no_worktree=True).exit == 0
    as_session(monkeypatch, HOLDER)
    out = A.pause(repo, "T2", note=NOTE, agent="", called_from=where)
    assert out.exit == 3 and "no control session" in out.reason, out.reason
    assert _item(repo, "T2").lease is not None and not _item(repo, "T2").paused
    # its own item is still its own
    assert A.pause(repo, "T1", note=NOTE, agent="", called_from=where).exit == 0


def test_the_same_session_claiming_a_second_item_owns_both(repo, where, monkeypatch):
    """A granted claim dates the owner record: the holder's later item is not older than it."""
    as_session(monkeypatch, HOLDER)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    assert run_cli(repo, "task", "add", "T2", "--title", "T2", "--globs", "b.py")[0] == 0
    assert A.claim(repo, "T2", agent="", called_from=where, no_worktree=True).exit == 0
    out = P.stop(repo, agent="", called_from=where, auto=True)
    assert sorted(out.data.get("paused")) == ["T1", "T2"], out.data


def test_the_session_less_claimer_still_leaves_its_own_claim(repo, where, monkeypatch):
    as_session(monkeypatch, None)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    out = P.stop(repo, agent="", called_from=where, auto=True)
    assert out.data.get("paused") == ["T1"], out.data


def test_shared_acquisition_id_keeps_timestamp_disambiguation():
    """A resolve-created fresh window shares an event id; only `at` selects the older one."""
    added = _make_event("task.added", "T", 1, title="t")
    old = _make_event(
        "lease.acquired", "T", 2, "lane", holder="lane", at=100.0, ttl_s=50, session="s1"
    )
    resolved = _make_event(
        "item.resolved",
        "T",
        3,
        "op",
        claim={
            "event": old.id,
            "holder": "lane",
            "lease": {
                "holder": "lane",
                "acquired_at": 100.0,
                "renewed_at": 100.0,
                "ttl_s": 50,
                "session": "s2",
                "event": old.id,
            },
        },
        at=200.0,
    )
    older_now_replayed = _make_event(
        "lease.renewed",
        "T",
        4,
        "lane",
        holder="lane",
        event=old.id,
        at=150.0,
        session="older-window-session",
    )
    pristine = deepcopy([added, old, resolved])
    item = fold([added, old, resolved, older_now_replayed]).items["T"]
    assert item.lease.acquired_at == 200.0
    assert item.lease.session == "s2"
    displaced = next(e for e in item.displaced if e["lease"]["acquired_at"] == 100.0)
    assert displaced["lease"]["session"] == "older-window-session"

    too_old = _make_event(
        "lease.renewed",
        "T",
        5,
        "lane",
        holder="lane",
        event=old.id,
        at=50.0,
        session="must-not-win-any-window",
    )
    unchanged = fold([*pristine, too_old]).items["T"]
    assert unchanged.lease.session == "s2"
    displaced = next(e for e in unchanged.displaced if e["lease"]["acquired_at"] == 100.0)
    assert displaced["lease"]["session"] == "s2"


def test_targeted_re_claim_overrides_the_timestamp_heuristic():
    """An explicit target beats clock skew; the displayed lease clock still stays monotonic."""
    added = _make_event("task.added", "T", 1, title="t")
    acquired = _make_event("lease.acquired", "T", 2, "lane", holder="lane", at=100.0, session="s1")
    renewed = _make_event(
        "lease.renewed",
        "T",
        3,
        "lane",
        holder="lane",
        event=acquired.id,
        at=99.5,
        session="s2",
    )
    lease = fold([added, acquired, renewed]).items["T"].lease
    assert lease.renewed_at == 100.0
    assert lease.session == "s2"


def test_delayed_re_claim_cannot_overwrite_a_newer_claim_window():
    """A renewal names its acquiring event, so an older window cannot claim the newer lease."""
    added = _make_event("task.added", "T", 1, title="t")
    old = _make_event(
        "lease.acquired", "T", 2, "lane", holder="lane", at=100.0, session="session-a"
    )
    released = _make_event("lease.released", "T", 3, "lane", holder="lane", event=old.id)
    current = _make_event(
        "lease.acquired", "T", 4, "lane", holder="lane", at=200.0, session="session-b"
    )
    delayed = _make_event(
        "lease.renewed",
        "T",
        5,
        "lane",
        holder="lane",
        event=old.id,
        at=210.0,
        session="session-a",
    )
    item = fold([added, old, released, current, delayed]).items["T"]
    assert item.lease.event == current.id
    assert item.lease.session == "session-b"


def test_late_re_claim_session_survives_contestant_redisplay():
    """Rival release promotes the renewed claim window AND its new controlling session."""
    added = _make_event("task.added", "T", 1, title="t")
    first = _make_event(
        "lease.acquired",
        "T",
        2,
        "lane",
        holder="lane",
        clone="clone-1",
        at=1000.0,
        ttl_s=1000,
        session="s1",
    )
    rival = _make_event(
        "lease.acquired",
        "T",
        3,
        "lane",
        holder="lane",
        clone="clone-2",
        at=1100.0,
        ttl_s=1000,
        session="other-clone-session",
    )
    renewed = _make_event(
        "lease.renewed",
        "T",
        4,
        "lane",
        holder="lane",
        event=first.id,
        at=950.0,  # backward clock: explicit target overrides the acquired_at heuristic
        session="s2",
    )
    contested = fold([added, first, rival, renewed]).items["T"]
    snapshot = next(h for h in contested.lease_contest if h["event"] == first.id)
    assert snapshot["lease"]["session"] == "s2"

    released = _make_event("lease.released", "T", 5, "lane", holder="lane", event=rival.id)
    promoted = fold([added, first, rival, renewed, released]).items["T"]
    assert promoted.lease.event == first.id
    assert promoted.lease.session == "s2"
    assert not promoted.lease_contest


def test_re_claim_session_survives_a_backward_clock_renewal(repo, monkeypatch):
    """A timestamp may not advance the lease clock, and must still transfer the claimant."""
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "T1", "--title", "T1", "--globs", "a.py")[0] == 0
    wall = L.time.time
    now = wall()
    monkeypatch.setattr(L.time, "time", lambda: now)
    as_session(monkeypatch, HOLDER)
    assert A.claim(repo, "T1", agent="", no_worktree=True).exit == 0
    monkeypatch.setattr(L.time, "time", lambda: now + 10)
    assert A.claim(repo, "T1", agent="", no_worktree=True).exit == 0  # session-bearing too
    monkeypatch.setattr(L.time, "time", lambda: now + 5)
    as_session(monkeypatch, REVIEWER)
    assert A.claim(repo, "T1", agent="", no_worktree=True).exit == 0
    monkeypatch.setattr(L.time, "time", wall)

    lease = _item(repo).lease
    assert lease.renewed_at == now + 10  # monotonic, backward renewal did not rewind the lease
    claim_events = [
        (e.kind, e.data.get("at"), e.data.get("session"), e.agent)
        for e in EventLog(repo).read_all()
        if e.kind in {"lease.acquired", "lease.renewed"}
    ]
    assert lease.session == REVIEWER.session, claim_events
    as_session(monkeypatch, HOLDER)
    assert A.pause(repo, "T1", note=NOTE, agent="").exit == 3
    as_session(monkeypatch, REVIEWER)
    assert A.pause(repo, "T1", note=NOTE, agent="").exit == 0


def test_with_owner_recording_off_the_lease_session_still_controls_access(repo, where, monkeypatch):
    """The knob suppresses only lane.owned, never the claim's own authoritative session."""
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + "\n[lane_owner]\nrecord_on_claim = false\n")
    before = len(EventLog(repo).read_all())
    as_session(monkeypatch, HOLDER)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0  # re-claim renewal
    events = [
        e
        for e in EventLog(repo).read_all()[before:]
        if e.kind in {"lease.acquired", "lease.renewed"} and e.subject == "T1"
    ]
    assert [e.data["session"] for e in events] == [HOLDER.session] * 4  # acquire+bind, twice
    assert _item(repo).lease.session == HOLDER.session
    as_session(monkeypatch, REVIEWER)
    out = P.stop(repo, agent="", called_from=where, auto=True)
    assert not out.data.get("paused"), out.data
    assert A.pause(repo, "T1", note=NOTE, agent="", called_from=where).exit == 3
    as_session(monkeypatch, HOLDER)
    out = P.stop(repo, agent="", called_from=where, auto=True)
    assert out.data.get("paused") == ["T1"], out.data


def test_recorded_lease_sessions_survive_turning_recording_off(repo, where, monkeypatch):
    """An on->off transition stops NEW evidence without un-owning existing per-lease claims."""
    as_session(monkeypatch, HOLDER)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    assert run_cli(repo, "task", "add", "T2", "--title", "T2", "--globs", "b.py")[0] == 0
    as_session(monkeypatch, REVIEWER)
    assert A.claim(repo, "T2", agent="", called_from=where, no_worktree=True).exit == 0
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + "\n[lane_owner]\nrecord_on_claim = false\n")

    # The latest NAME owner is REVIEWER: that still cannot replace T1's recorded claimant.
    out = A.pause(repo, "T1", note=NOTE, agent="", called_from=where)
    assert out.exit == 3, out.reason
    as_session(monkeypatch, HOLDER)
    assert A.pause(repo, "T1", note=NOTE, agent="", called_from=where).exit == 0

    # A third session re-claiming with owner-recording off writes its own lease fact and becomes
    # the valid claimant; the legacy lane.owned stream stays off without weakening ownership.
    as_session(monkeypatch, session("third-session", 300))
    out = A.claim(repo, "T2", agent="", called_from=where, no_worktree=True)
    assert out.exit == 0, out.reason
    assert _item(repo, "T2").lease.session == "third-session"
    renewed = [
        e for e in EventLog(repo).read_all() if e.kind == "lease.renewed" and e.subject == "T2"
    ]
    assert renewed[-1].data["session"] == "third-session"
    assert A.pause(repo, "T2", note=NOTE, agent="", called_from=where).exit == 0


def test_an_owner_already_on_record_is_still_compared_after_recording_is_turned_off(
    repo, where, monkeypatch
):
    """The knob stops NEW owner records; it does not un-own a claim that has one."""
    as_session(monkeypatch, HOLDER)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    holder = _item(repo).lease.holder
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + "\n[lane_owner]\nrecord_on_claim = false\n")
    as_session(monkeypatch, REVIEWER)
    assert not P.stop(repo, agent="", called_from=where).data.get("paused")
    assert A.pause(repo, "T1", note=NOTE, agent="", called_from=where).exit == 3
    assert _item(repo).lease.holder == holder and not _item(repo).paused


def test_a_stale_owner_from_before_this_claim_does_not_pin_the_name_while_recording_is_off(
    repo, where, monkeypatch
):
    """An earlier session owned the name and is gone; recording is then turned off, so the
    next claimer cannot refresh the record. That old record is not this claim's owner."""
    as_session(monkeypatch, HOLDER)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    assert A.release(repo, "T1", agent="").exit == 0
    cfgfile = repo / ".ddflow" / "config.toml"
    cfgfile.write_text(cfgfile.read_text() + "\n[lane_owner]\nrecord_on_claim = false\n")
    as_session(monkeypatch, REVIEWER)  # the next, legitimate holder, in another session
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    assert A.pause(repo, "T1", note=NOTE, agent="", called_from=where).exit == 0


# -- pause decides under the lock, as stop does ------------------------------------------------


def test_pause_checks_ownership_again_under_the_append_lock(repo, where, monkeypatch):
    """A claim that lands between pause's first look and its write wins: the pause that was
    allowed a moment ago writes nothing."""
    as_session(monkeypatch, None)
    assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
    holder = _item(repo).lease.holder
    real = P._save

    def claimed_meanwhile(repo_, cfg, it):
        # the real holder's session claims again just before the pause takes the lock
        monkeypatch.setattr(OW, "current_instance", lambda c: HOLDER)
        assert A.claim(repo, "T1", agent="", called_from=where).exit == 0
        monkeypatch.setattr(OW, "current_instance", lambda c: REVIEWER)
        return real(repo_, cfg, it)

    monkeypatch.setattr(P, "_save", claimed_meanwhile)
    out = A.pause(repo, "T1", note=NOTE, agent="", called_from=where)
    assert out.exit == 3, out.data
    it = _item(repo)
    assert it.lease is not None and it.lease.holder == holder and not it.paused
