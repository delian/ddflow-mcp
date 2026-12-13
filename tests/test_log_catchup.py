"""The lease doors fold the log outside the events lock and apply only the appended tail under
it (Block-replay-under-events-lock).

On a busy swarm the log moves during every fold, so `decide_then_append` ran out of retries
and replayed the whole history (seconds, hundreds of megabytes) with the global lock held.
The safety rule under test: whatever was read outside the lock, every event appended since is
applied before the decision, so two claimers can never both win.
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.config import Config
from ddflow.core import model as M
from ddflow.infra.log import EventLog
from ddflow.infra.log._lock import _HELD, _held_key
from ddflow.services import leases as L


def _catchup():
    """Imported where used: the lease-door tests must also run against the code without it."""
    from ddflow.infra.log import _catchup

    return _catchup


def _seed(repo: Path) -> None:
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    for item in ("T1", "T2"):
        log.append("task.added", item, {"parent": "P1", "title": item, "globs": [f"s/{item}/*"]})
    # a lease already held, so the machine-local lease snapshot exists (its first build, like a
    # rebuild after it ages out, still folds where it is made)
    log.append("task.added", "T0", {"parent": "P1", "title": "T0", "globs": ["s/T0/*"]})
    L.acquire(EventLog(repo, "earlier"), Config.load(repo), "T0")


class _Folds:
    """Count the whole-log replays, and let a concurrent writer append during each one made
    without the lock."""

    def __init__(self, repo: Path, monkeypatch, *, during=None) -> None:
        self.held = 0
        self.free = 0
        self._busy = False
        self._n = itertools.count()
        key = _held_key(EventLog(repo, "probe").lock_path)
        real = M.earliest_ts

        def counted(events):
            if self._busy:
                return real(events)
            if _HELD.get(key, 0):
                self.held += 1
            else:
                self.free += 1
                self._busy = True
                try:
                    if during is not None:
                        during()
                    else:
                        EventLog(repo, "noise").append(
                            "session.note", "noise", {"text": f"n{next(self._n)}"}
                        )
                finally:
                    self._busy = False
            return real(events)

        monkeypatch.setattr(M, "earliest_ts", counted)


def _acquired(repo: Path, item: str) -> list[str]:
    log = EventLog(repo, "reader")
    return [e.agent for e in log.read_all() if e.kind == "lease.acquired" and e.subject == item]


def test_a_claim_on_a_moving_log_never_replays_it_under_the_lock(repo, monkeypatch):
    _seed(repo)
    cfg = Config.load(repo)
    folds = _Folds(repo, monkeypatch)

    lease = L.acquire(EventLog(repo, "a"), cfg, "T1")

    assert lease.holder == "a"
    assert folds.free >= 1, "nothing was folded: the counter is not wired to fold"
    assert folds.held == 0, f"{folds.held} whole-log replays with the events lock held"


def test_release_and_renew_never_replay_under_the_lock(repo, monkeypatch):
    _seed(repo)
    cfg = Config.load(repo)
    L.acquire(EventLog(repo, "a"), cfg, "T1")
    folds = _Folds(repo, monkeypatch)

    assert L.renew(EventLog(repo, "a"), "T1")
    assert L.release(EventLog(repo, "a"), "T1")

    assert folds.held == 0


def test_a_claim_landing_between_the_fold_and_the_lock_is_seen(repo, monkeypatch):
    """B claims after A has folded and before A takes the lock: A must lose."""
    _seed(repo)
    cfg = Config.load(repo)
    once = iter([True])

    def b_claims():
        if next(once, False):
            L.acquire(EventLog(repo, "b"), cfg, "T1")

    folds = _Folds(repo, monkeypatch, during=b_claims)

    with pytest.raises(L.LeaseError):
        L.acquire(EventLog(repo, "a"), cfg, "T1")

    assert _acquired(repo, "T1") == ["b"]
    assert folds.held == 0


def _view(repo: Path):
    CU = _catchup()
    log = EventLog(repo, "viewer")
    cursor = CU.capture(log.dir)
    events = log.read_all()
    return log, cursor, {e.id for e in events}


def test_the_tail_is_exactly_what_was_appended(repo):
    CU = _catchup()
    _seed(repo)
    log, cursor, seen = _view(repo)
    old = EventLog(repo, "seed").append("session.note", "x", {"text": "old shard"})
    new = EventLog(repo, "late").append("session.note", "x", {"text": "new shard"})

    events, after = CU.appended(log.dir, cursor, seen)

    assert [e.id for e in events if e.kind == "session.note"] == [old.id, new.id]
    assert CU.appended(log.dir, after, seen | {e.id for e in events})[0] == []


def test_a_torn_last_line_at_capture_is_read_once_it_is_whole(repo):
    CU = _catchup()
    _seed(repo)
    log = EventLog(repo, "seed")
    ev = EventLog(repo, "other").append("session.note", "x", {"text": "whole"})
    shard = log.dir / "other.jsonl"
    line = shard.read_bytes()
    shard.write_bytes(line + line[:40])
    cursor = CU.capture(log.dir)
    shard.write_bytes(line + line)

    events, _ = CU.appended(log.dir, cursor, set())

    assert [e.id for e in events if e.kind == "session.note"] == [ev.id]


@pytest.mark.parametrize("how", ["shrunk", "rewritten", "removed", "torn"])
def test_anything_but_an_append_is_not_followed(repo, how):
    CU = _catchup()
    _seed(repo)
    log, cursor, seen = _view(repo)
    shard = log.dir / "seed.jsonl"
    data = shard.read_bytes()
    lines = data.splitlines(keepends=True)
    if how == "shrunk":
        shard.write_bytes(b"".join(lines[:-1]))
    elif how == "rewritten":
        shard.write_bytes(
            b"".join(lines[:-1]) + lines[-1].replace(b"task.added", b"task.Added") + lines[0]
        )
    elif how == "removed":
        shard.unlink()
    else:
        shard.write_bytes(data + b'{"agent":')

    assert CU.appended(log.dir, cursor, seen) is None


def test_extend_takes_a_session_note_but_not_an_adoption(repo):
    _seed(repo)
    log = EventLog(repo, "seed")
    state = M.fold(log.read_all(), strict=False)
    note = log.append("session.note", "x", {"text": "plain"})
    with pytest.raises(ValueError):  # without the adopted ids, a State cannot tell
        M.extend(state, [note])
    M.extend(state, [note], adopted=set())
    assert state.event_count == M.fold(log.read_all(), strict=False).event_count
    adopted = log.append("session.note", "x", {"text": "kept", "adopted_from": "e0"})
    with pytest.raises(ValueError):
        M.extend(state, [adopted], adopted=set())


def test_the_claim_heartbeat_and_release_commands_never_replay_under_the_lock(repo, monkeypatch):
    """The commands an agent runs all day, end to end, a refused claim (recorded as waiting)
    included."""
    _seed(repo)
    folds = _Folds(repo, monkeypatch)

    assert LC.claim(repo, "T1", agent="a", no_worktree=True).exit == 0
    assert LC.claim(repo, "T1", agent="b", no_worktree=True).exit == 3
    assert LC.heartbeat(repo, "T1", agent="a").exit == 0
    assert LC.release(repo, "T1", agent="a").exit == 0

    assert folds.free >= 1
    assert folds.held == 0, f"{folds.held} whole-log replays with the events lock held"


def test_a_throwaway_mark_on_the_held_state_does_not_reach_the_next_hand_out(repo):
    """`claim --break` marks leases expired on its snapshot while it judges them; the same
    held State is handed out again for the decision."""
    from ddflow.services.logview import log_view, view_state

    _seed(repo)
    log = EventLog(repo, "a")
    with log_view():
        held = view_state(log).items["T0"].lease
        held.expired_at = "2026-01-01T00:00:00Z"
        assert view_state(log).items["T0"].lease.expired_at == ""


def test_a_snapshot_built_from_a_shard_that_is_gone_is_rebuilt(repo):
    from ddflow.services.leases import snapshot as SN

    _seed(repo)
    log = EventLog(repo, "a")
    cfg = Config.load(repo)
    now = SN.H.CLOCK.wall()
    stamp = SN.H.config_stamp(log.root)
    log.append("session.note", "n", {"text": "x"})
    size = log.shard.stat().st_size
    cur = SN._doc({}, {}, cfg, now, log, stamp)
    assert SN._continues(cur, log, cfg, (log.shard.name, size, size), now, stamp)
    cur["marks"]["gone.jsonl"] = 10
    assert not SN._continues(cur, log, cfg, (log.shard.name, size, size), now, stamp)


def test_what_a_caller_changes_in_place_does_not_reach_the_held_view(repo):
    from ddflow.services.logview import log_view, view_events, view_state

    _seed(repo)
    log = EventLog(repo, "a")
    with log_view():
        lease = view_state(log).items["T0"].lease
        lease.globs.append("s/more/*")
        assert view_state(log).items["T0"].lease.globs == ["s/T0/*"]
        lease = view_state(log).items["T0"].lease
        lease.complexity_estimate["nested"] = ["a"]
        lease = view_state(log).items["T0"].lease
        lease.complexity_estimate.setdefault("deep", []).append("b")
        estimate = view_state(log).items["T0"].lease.complexity_estimate
        assert "nested" not in estimate and "deep" not in estimate
        held = view_events(log)
        count = len(held)
        held.clear()
        assert len(view_events(log)) == count


def test_a_directory_named_like_a_shard_is_not_one(repo):
    CU = _catchup()
    _seed(repo)
    log = EventLog(repo, "a")
    (log.dir / "odd.jsonl").mkdir()

    assert "odd.jsonl" not in CU.capture(log.dir)


def test_a_held_views_copy_shares_no_nested_container():
    from ddflow.services.logview import _copied

    fields = {"complexity_estimate": {"score": ["old"]}}
    kept = _copied(fields)
    fields["complexity_estimate"]["score"].append("x")

    assert kept == {"complexity_estimate": {"score": ["old"]}}
