"""Supervision reuses the recorded park, landing, and merge queue."""

from ddflow.config import Config
from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.core.records import Item, Lease, State
from ddflow.services import mergequeue, parking
from ddflow.services.dispatch.supervise import supervise


def _state(*ids):
    return State(items={item: Item(id=item, kind="task") for item in ids})


def _park(state, item, lane, *, needs="blocker", at="2026-01-01", dirty=()):
    parking.parked_of(state)[item] = {
        "item": item,
        "holder": lane,
        "worktree": f".ddflow/worktrees/{item}",
        "state": parking.PARKED,
        "restore": {"kind": parking.ITEM, "target": needs},
        "at": at,
        "dirty": list(dirty),
    }


def _landing(item, sha):
    return Event(kind="worktree.merged", subject=item, data={"sha": sha})


def test_a_merge_wakes_the_planner_and_makes_its_park_resumable(tmp_path):
    state = _state("fix", "blocker")
    cfg = Config()
    _park(state, "fix", "worker")
    landed = _landing("blocker", "sha")
    before = supervise(tmp_path, state, cfg, 1, stopped_lanes={"worker"})
    assert not before.resumes
    assert before.tick_after is None
    state.items["blocker"].merged_sha = "sha"
    after = supervise(tmp_path, state, cfg, 1, stopped_lanes={"worker"}, landings=[landed])
    assert after.tick_after == landed
    assert [(r.lane, r.item, r.worktree) for r in after.resumes] == [
        ("worker", "fix", ".ddflow/worktrees/fix")
    ]
    # Only a new batch of landing events requests a refill. The park survives independently.
    later = supervise(tmp_path, state, cfg, 1, stopped_lanes={"worker"})
    assert later.tick_after is None
    assert later.resumes == after.resumes


def test_resume_checks_owned_stopped_lanes_and_keeps_the_oldest_per_lane(tmp_path):
    state = _state("older", "newer", "peer", "blocker")
    state.items["blocker"].merged_sha = "sha"
    _park(state, "newer", "worker", at="2026-01-02")
    _park(state, "older", "worker", dirty=("in-progress.py",))
    _park(state, "peer", "another-controllers-lane")
    cfg = Config()
    result = supervise(tmp_path, state, cfg, 1, stopped_lanes={"worker"})
    assert [(r.item, r.requires_inspection) for r in result.resumes] == [("older", True)]
    cfg.lanes.auto_resume = "off"
    assert not supervise(tmp_path, state, cfg, 1, stopped_lanes={"worker"}).resumes


def test_a_lane_holding_another_live_lease_is_not_offered_a_resume(tmp_path):
    state = _state("parked", "active", "blocker")
    state.items["blocker"].merged_sha = "sha"
    state.items["active"].lease = Lease("worker", acquired_at=0, renewed_at=0, ttl_s=60)
    _park(state, "parked", "worker")
    cfg = Config()
    result = supervise(tmp_path, state, cfg, 1, stopped_lanes=frozenset({"worker"}))
    assert result.resumes == ()


def test_a_batch_requests_one_tick_at_the_latest_recorded_landing(tmp_path):
    state = _state("first", "last")
    latest = _landing("last", "last-sha")
    events = [
        _landing("first", "first-sha"),
        latest,
        _landing("last", ""),
        Event(kind="item.completed", subject="last"),
    ]
    # The cursor can observe landings before this state is refreshed.
    assert not state.items["last"].merged_sha
    result = supervise(tmp_path, state, Config(), 1, stopped_lanes=set(), landings=events)
    assert result.tick_after == latest


def test_removing_a_landed_item_does_not_cancel_its_refill(tmp_path):
    landing = _landing("blocker", "sha")
    events = [
        Event("task.added", "blocker"),
        landing,
        Event("task.removed", "blocker"),
    ]
    state = fold(events)
    assert state.items["blocker"].removed
    result = supervise(tmp_path, state, Config(), 1, stopped_lanes=set(), landings=events)
    assert result.tick_after == landing


def test_supervision_preserves_the_integrators_live_order(tmp_path):
    state = _state()
    entries = [
        mergequeue.add(tmp_path, item, agent="worker", keep_history=10)[0]
        for item in ("done", "older", "newer")
    ]
    entries[0].state = mergequeue.MERGED
    entries[1].state = mergequeue.RUNNING
    for entry in entries[:2]:
        mergequeue.save(tmp_path, entry)
    result = supervise(tmp_path, state, Config(), 1, stopped_lanes=set())
    assert result.merge_order == ("older", "newer")
