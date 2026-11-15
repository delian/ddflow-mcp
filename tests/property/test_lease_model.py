"""The lease, as a property (B-gap-fold-properties; D-unify 4).

`evstrategies` builds arbitrary merged logs, and `test_fold_properties` pins the fold's
algebra. This file pins the LEASE the fold projects from those logs against a model: a
small state machine over acquire / renew / release / expire, described independently of
`ddflow.core.handlers.leases`, whose prediction the real `fold` must match on random
interleavings. Two of the failure classes in the project's own history fall out of it:

- a renewal may only move a claim's clock FORWARD (a stale renewal reordered after a
  re-acquisition must not set `renewed_at` back, or a live lease reads expired);
- a recorded expiry keeps the lease marked (`expired_at`, `ttl_s = 0`) so `live()` is
  false while recovery still sees the worktree.

Because the model and the generation share one `advance` step, they can never drift from
each other; the thing under test is `fold`, which is implemented elsewhere.

Skew and out-of-order:

- *Clock skew within bounds*: the wall-clock `at` on an event may lead or lag the model
  clock by a few seconds, as another clone's clock does. A lagging renew is stale and
  must be ignored by both.
- *A decreasing shard*: a shard whose Lamport values run DOWN (a merge brought events in
  out of order) is restored by the read's sort; the model applied to the restored order
  must equal the fold of the same restored order.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from evstrategies import TASKS, event
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from ddflow.core.admission import conflicts
from ddflow.core.events import Event
from ddflow.core.model import DONE, GateOutcome, fold
from ddflow.infra.log import _sorted_unique

#: The lease TTLs the model may grant, and the grace `live()` adds to them.
TTLS = [600, 1800]
GRACE = 120
#: A shared glob overlaps nothing (a changelog every item edits; B07878037ab).
SHARED = ["CHANGELOG.md"]
#: `unit_tests` is a required gate in this project and one `evidence_required` names.
G = "unit_tests"


@dataclass
class _Snap:
    """One claim, as the model sees it. `expired_at` is the empty string until a
    `lease.expired` is folded, mirroring `Lease`'s marker rather than a sentinel time."""

    holder: str = ""
    acquired_at: float = 0.0
    renewed_at: float = 0.0
    ttl_s: int = 0
    expired_at: str = ""
    globs: list[str] = field(default_factory=list)

    def live(self, now: float) -> bool:
        return not self.expired_at and not (now - self.renewed_at > self.ttl_s + GRACE)


def _snap_live(snap: _Snap | None, now: float) -> bool:
    return snap is not None and snap.live(now)


def advance(snap: _Snap | None, kind: str, data: dict, ts: str) -> _Snap | None:
    """The model's one step: what a visible claim becomes after one lease event.

    Written from the lease rules, NOT from ``ddflow.core.handlers.leases``: the point is
    for `fold` to agree with this independently-described model.
    """
    if kind == "lease.acquired":
        at = float(data.get("at", 0.0))
        return _Snap(
            holder=data.get("holder", ""),
            acquired_at=at,
            renewed_at=at,
            ttl_s=int(data.get("ttl_s", 1800)),
            globs=list(data.get("globs", [])),
        )
    if snap is None:
        return snap
    holder = data.get("holder")
    if kind == "lease.expired":
        if holder is not None and holder != snap.holder:
            return snap
        out = replace(snap)
        out.ttl_s = 0
        out.expired_at = ts
        return out
    if kind == "lease.released":
        return None if holder is None or holder == snap.holder else snap
    if kind == "lease.renewed":
        if holder is not None and holder != snap.holder:
            return snap  # someone else's claim being renewed: no visible effect here
        at = float(data.get("at", snap.renewed_at))
        if at < snap.renewed_at:
            return snap  # a renewal may only move the clock FORWARD
        out = replace(snap)
        out.renewed_at = at
        return out
    return snap


def _item_globs(tid: str) -> list[str]:
    """A glob unique to this item, so two items can be live at once (the no-overlap
    invariant is asserted, not vacuous)."""
    return [f"src/task_{tid}.py"]


def _matches(it_lease, snap: _Snap | None, now: float) -> bool:
    if snap is None:
        return it_lease is None
    return (
        it_lease is not None
        and it_lease.holder == snap.holder
        and it_lease.renewed_at == snap.renewed_at
        and it_lease.acquired_at == snap.acquired_at
        and it_lease.ttl_s == snap.ttl_s
        and (it_lease.expired_at == "") == (snap.expired_at == "")
        and it_lease.live(now, GRACE) == snap.live(now)
    )


def _invariant_list(state, now: float) -> None:
    """The invariant list the task names, over one folded state (checked after every step).

    - no two live leases overlap on non-shared globs;
    - a completed item has its required gate satisfied, a passed evidence-required gate
      carries evidence, and `unavailable` / `partial` is never counted as a pass.
    """
    # (1) No two live leases overlap on non-shared globs.
    live = list(state.active_leases(now, GRACE).items())
    for i, (a, la) in enumerate(live):
        for b, lb in live[i + 1 :]:
            assert not conflicts(la.globs, lb.globs, SHARED), (a, b)
    # (4) unavailable is never counted as a pass.
    assert not GateOutcome.UNAVAILABLE.satisfies(True)
    assert not GateOutcome.UNAVAILABLE.satisfies(False)
    for it in state.items.values():
        # (2) A completed item has its required gate satisfied.
        if it.state == DONE:
            assert it.gate_satisfied(G, True), it.id
        # (3) A passed evidence-required gate carries evidence.
        if it.gate_outcome(G) == "passed":
            assert it.gates[G].evidence, it.id
        if it.gate_outcome(G) in ("unavailable", "partial"):
            assert not it.gate_satisfied(G, True), it.id


class LeaseAndGatesMachine(RuleBasedStateMachine):
    """One log: a fixed set of items, leased and released by one clone whose clock skews a
    few seconds, unit_tests recorded and items completed exactly as the writers would.
    `the_fold_matches_the_model_and_the_invariants` runs after every step."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[Event] = []
        self.now = 1_000_000.0
        self.lamport = 0
        for i, tid in enumerate(TASKS):
            self.events.append(
                event("task.added", tid, {"title": tid, "globs": _item_globs(tid)}, "a1", i + 1)
            )
            self.lamport = i + 1
        self.holdings: dict[str, _Snap | None] = dict.fromkeys(TASKS)
        self.gate_last: dict[str, str] = {}
        self.completed: set[str] = set()

    def _append(self, kind: str, subject: str, data: dict) -> None:
        self.lamport += 1
        ev = event(kind, subject, data, "a1", self.lamport)
        self.events.append(ev)
        self.holdings[subject] = advance(self.holdings.get(subject), kind, data, ev.ts)

    @rule(tid=st.sampled_from(TASKS), ttl=st.sampled_from(TTLS), ahead=st.integers(-3, 6))
    def acquire(self, tid, ttl, ahead):
        snap = self.holdings[tid]
        at = self.now + ahead
        if snap is None or not snap.live(at):
            self._append(
                "lease.acquired",
                tid,
                {"holder": "a2", "kind": "task", "at": at, "ttl_s": ttl, "globs": _item_globs(tid)},
            )

    @precondition(lambda self: any(s is not None for s in self.holdings.values()))
    @rule(tid=st.sampled_from(TASKS), ahead=st.integers(-3, 6))
    def renew(self, tid, ahead):
        snap = self.holdings[tid]
        if snap is not None and not snap.expired_at:
            self._append("lease.renewed", tid, {"holder": snap.holder, "at": self.now + ahead})

    @precondition(lambda self: any(s is not None for s in self.holdings.values()))
    @rule(tid=st.sampled_from(TASKS), step=st.integers(1, 5))
    def release(self, tid, step):
        self.now += step
        snap = self.holdings[tid]
        if snap is not None:
            self._append("lease.released", tid, {"holder": snap.holder})

    @precondition(lambda self: any(s is not None for s in self.holdings.values()))
    @rule(tid=st.sampled_from(TASKS), step=st.integers(1, 5))
    def expire(self, tid, step):
        self.now += step
        snap = self.holdings[tid]
        if snap is not None and not snap.expired_at:
            self._append("lease.expired", tid, {"holder": snap.holder})

    @precondition(lambda self: any(t not in self.completed for t in TASKS))
    @rule(
        tid=st.sampled_from(TASKS),
        outcome=st.sampled_from(["passed", "unavailable"]),
        step=st.integers(1, 5),
    )
    def record_gate(self, tid, outcome, step):
        if tid in self.completed:
            return  # a completed item's gate is not re-recorded by the writer
        self.now += step
        data = {"gate": G}
        if outcome == "passed":
            data["evidence"] = {"command": "pytest -q", "exit_code": "0"}
        else:
            data["reason"] = "endpoint down"
        self._append(f"gate.{outcome}", tid, data)
        self.gate_last[tid] = outcome

    @precondition(lambda self: self._gated())
    @rule(tid=st.sampled_from(TASKS), step=st.integers(1, 5))
    def complete(self, tid, step):
        if self.gate_last.get(tid) != "passed" or tid in self.completed:
            return
        self.now += step
        self._append("item.completed", tid, {"kind": "task", "sha": "abc1234"})
        self.completed.add(tid)

    def _gated(self) -> bool:
        return any(self.gate_last.get(t) == "passed" and t not in self.completed for t in TASKS)

    @invariant()
    def the_fold_matches_the_model_and_the_invariants(self):
        state = fold(self.events, strict=False)
        assert state.fold_problems == [] and state.skipped_kinds == {}, state.skipped_kinds
        now = self.now
        for tid in TASKS:
            it = state.items.get(tid)
            assert it is not None
            assert _matches(it.lease, self.holdings[tid], now), (tid, it.lease, self.holdings[tid])
        _invariant_list(state, now)


LeaseAndGatesMachine.TestCase.settings = settings(
    max_examples=40, stateful_step_count=40, deadline=None, database=None
)
test_lease_and_gates = LeaseAndGatesMachine.TestCase


SETTINGS = settings(max_examples=40, deadline=None, database=None)


@SETTINGS
@given(st.randoms(use_true_random=False))
def test_a_decreasing_shard_restores_and_the_model_still_matches(rnd):
    """A monotonic history reversed: a shard whose Lamport values run DOWN, restored by
    the sort; the model applied to the restored order equals the fold of it."""
    events: list[Event] = []
    lamport = 0
    holdings: dict[str, _Snap | None] = dict.fromkeys(TASKS)
    for i, tid in enumerate(TASKS):
        events.append(
            event("task.added", tid, {"title": tid, "globs": _item_globs(tid)}, "a1", i + 1)
        )
        lamport = i + 1
    now = 1_000_000.0
    for _ in range(24):
        lamport += rnd.randint(1, 4)
        now += rnd.randint(1, 5)
        tid = TASKS[lamport % len(TASKS)]
        snap = holdings[tid]
        at = now + rnd.randint(-3, 6)
        if snap is None or not snap.live(at):
            data = {
                "holder": "a2",
                "kind": "task",
                "at": at,
                "ttl_s": rnd.choice(TTLS),
                "globs": _item_globs(tid),
            }
            holdings[tid] = advance(snap, "lease.acquired", data, f"t{lamport}")
            events.append(event("lease.acquired", tid, data, "a1", lamport))
        else:
            data = {"holder": snap.holder, "at": at}
            holdings[tid] = advance(snap, "lease.renewed", data, f"t{lamport}")
            events.append(event("lease.renewed", tid, data, "a1", lamport))
    decreasing = list(reversed(events))
    restored = _sorted_unique(decreasing)
    assert [e.id for e in restored] == [e.id for e in events]
    state = fold(restored, strict=False)
    assert state.fold_problems == []
    for tid in TASKS:
        it = state.items.get(tid)
        assert it is not None
        snap = holdings[tid]
        if snap is None:
            assert it.lease is None, tid
        else:
            assert it.lease is not None and it.lease.holder == snap.holder, (tid, snap, it.lease)
            assert it.lease.renewed_at == snap.renewed_at, (tid, snap, it.lease)
            assert it.lease.live(now, GRACE) == snap.live(now), (tid, snap, it.lease)
