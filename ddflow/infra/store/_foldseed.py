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

What it does not do: a log that grew between the load and the lookup is folded again, whole.
A fold is not incremental (`fold` replays from an empty State; the loader also overlays and
localises the State it holds, so it is not a pristine base to continue from).
"""

from __future__ import annotations

import operator
import weakref

from ...core.model import State

#: How many (state, events) pairs are remembered at once.
SEED_MAX = 4

#: (weak reference to the State, the events it was folded from), oldest first.
_SEEDS: list[tuple[weakref.ref, list]] = []


def _prune() -> None:
    _SEEDS[:] = [s for s in _SEEDS if s[0]() is not None]
    del _SEEDS[: max(0, len(_SEEDS) - SEED_MAX)]


def seed_fold(state: State, events: list) -> None:
    """Remember that ``state`` was folded from exactly ``events``."""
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
