"""The fold of `item.paused`: an agent stepped away from an item on purpose.

The lease it gives back is its own `lease.released`, which returns the item to OPEN. This
keeps the note for whoever comes next, and marks the lease as one that took the item on: a
takeover that never started is otherwise handed back RUNNING as a crash signal, and a pause
says the opposite. Pure."""

from __future__ import annotations

from ..events import Event
from ..records import State


def h_paused(st: State, ev: Event) -> None:
    it = st.items.get(ev.subject)
    if it is None:
        return
    d = ev.data
    it.paused = {
        "note": d.get("note", ""),
        "by": ev.agent,
        "at": ev.ts,
        "sha": d.get("sha", ""),
        "branch": d.get("branch", ""),
        "worktree": d.get("worktree", ""),
        "uncommitted": d.get("uncommitted", 0),
        "not_committed": d.get("not_committed", ""),
        "next": d.get("next", ""),
        "owed": list(d.get("owed") or []),
    }
    if it.lease is not None:
        it.lease.started = True


PAUSE_HANDLERS = {"item.paused": h_paused}
