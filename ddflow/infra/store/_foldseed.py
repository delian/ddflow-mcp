"""The fold seed: one fold of the log per process, shared with the index.

A read command loads the project (`api._base._load_fresh`: read the log, fold it) and then
brings the index current (`Store.ensure`: read the log, fold it AGAIN to project it). On a
300k-event log each fold is seconds, and `similar` / `bug found` paid both (bug B3c0bc94fc3).
The loader hands the State it folded and the events it folded it from to `seed_fold`; `Store`
asks `seeded_fold(events)` before it folds.

It is a cache, derived and bounded, never a record:

* keyed on IDENTITY: a seed answers only for a list holding the very Event objects (the same
  count, every one `is`) it was folded from. Any append, rewrite or re-parse makes other
  objects, so the lookup misses and the caller folds the log it is looking at;
* the State is held weakly and the events only while the State lives, so nothing outlives
  the command that made it; at most `SEED_MAX` are kept, oldest dropped first;
* nothing is persisted: a new process starts empty and folds, which is what the log being
  the only source of truth means (`clear_seeds` is the reset tests use).

The loader re-times leases in the State it holds (`services.leaseclock.localize`: by this
clone's clock and local ledgers), and the index must hold what the LOG says (B-IDX-lease-seed).
So a State is seeded BEFORE that, `seed_fold` keeps the renewal times it was folded with, and
`as_folded` is the State the index is projected from.

What it does not do: a log that grew between the load and the lookup is folded again, whole.
A fold is not incremental (`fold` replays from an empty State; the loader also overlays and
localises the State it holds, so it is not a pristine base to continue from).
"""

from __future__ import annotations

import copy
import operator
import weakref

from ...core.model import State

#: How many (state, events) pairs are remembered at once.
SEED_MAX = 4

#: (weak reference to the State, the events it was folded from), oldest first.
_SEEDS: list[tuple[weakref.ref, list]] = []

#: id(State) -> (weak reference to it, its event count when seeded, item id -> the lease renewal
#: the log records). Lives as long as its State, past the State's turn in `_SEEDS`.
_RECORDED: dict[int, tuple[weakref.ref, int, dict[str, float]]] = {}


def _recorded(state: State) -> dict[str, float] | None:
    held = _RECORDED.get(id(state))
    if held is None or held[0]() is not state or held[1] != state.event_count:
        return None
    return held[2]


def is_recorded(state: State) -> bool:
    """Is it known what the log says about the leases of ``state``?"""
    return _recorded(state) is not None


def as_folded(state: State) -> State:
    """``state`` with every lease renewed when the LOG says: itself when no lease was re-timed
    since it was seeded, else a copy sharing all but those leases. ``state`` is not changed: the
    command that holds it keeps its own times."""
    moved = {}
    for item, renewed_at in (_recorded(state) or {}).items():
        it = state.items.get(item)
        if it is not None and it.lease is not None and it.lease.renewed_at != renewed_at:
            moved[item] = copy.copy(it)
            moved[item].lease = copy.copy(it.lease)
            moved[item].lease.renewed_at = renewed_at
    if not moved:
        return state
    out = copy.copy(state)
    out.items = {**state.items, **moved}
    return out


def _prune() -> None:
    _SEEDS[:] = [s for s in _SEEDS if s[0]() is not None]
    del _SEEDS[: max(0, len(_SEEDS) - SEED_MAX)]


def seed_fold(state: State, events: list) -> None:
    """Remember that ``state`` was folded from exactly ``events``. Call it on the fold as it
    was made, before anything re-times a lease; seeding the same State again keeps the times of
    the first call."""
    if not is_recorded(state):
        key = id(state)
        _RECORDED[key] = (
            weakref.ref(state, lambda _r, k=key: _RECORDED.pop(k, None)),
            state.event_count,
            {i: it.lease.renewed_at for i, it in state.items.items() if it.lease is not None},
        )
    _prune()
    _SEEDS[:] = [s for s in _SEEDS if s[0]() is not state]
    _SEEDS.append((weakref.ref(state), events))
    _prune()


def seeded_fold(events: list) -> State | None:
    """The State folded from exactly these events (every one the same object), or None."""
    n = len(events)
    if not n:
        return None
    for ref, held in reversed(_SEEDS):
        state = ref()
        if (
            state is not None
            and state.event_count == n == len(held)
            and all(map(operator.is_, events, held))
        ):
            return state
    return None


def seed_count() -> int:
    _prune()
    return len(_SEEDS)


def clear_seeds() -> None:
    _SEEDS.clear()
    _RECORDED.clear()
