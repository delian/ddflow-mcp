"""Which lanes `ddflow lanes` lists by default, and the footer that says what it left out.

A roster of every agent ever seen is mostly ghosts (`gone`: no event for
`[lanes].ghost_after_s`), so the default table lists the lanes that matter, never more than
`[output].max_rows`, and counts the rest: the cut is always visible (r-bounded-everything).
`--all` lists every lane; the row cap lifts with it unless `[output].allow_full` is false.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import ddflow.services.lanes.states as S

from ...config import Config
from .ledger import Lane

#: The order a cut keeps lanes in: running work, then stopped work, then what waits, then idle
#: lanes, and the gone ones last. Within a rank the lane name decides.
_RANK = (
    (S.ACTIVE, 0),
    (S.UNFINISHED, 1),
    ((S.WAIT_GLOB, S.WAIT_DEP), 2),
    ((S.IDLE_READY, S.IDLE, S.STOPPED_DONE), 3),
)


def _rank(lane: Lane) -> int:
    for states, rank in _RANK:
        if lane.state in states:
            return rank
    return 4


@dataclass(frozen=True)
class Roster:
    """The lanes to print (by name), what was left out and the footer saying so."""

    shown: tuple[Lane, ...]
    gone: int  #: ghost lanes left out of the default table
    more: int  #: lanes cut by the row cap
    footer: str

    def counts(self) -> dict[str, int]:
        return {"gone": self.gone, "more": self.more}


def _row_cap(cfg: Config, show_all: bool) -> tuple[int, bool]:
    """(rows, locked): the row cap in force, and whether no call may lift it (`allow_full`
    false: then `--all` lists the ghosts too but the cap stays)."""
    out = cfg.output
    if not out.allow_full:
        return out.max_rows or type(out)().max_rows, True
    return (0 if show_all else out.max_rows), False


def select_roster(lanes: Sequence[Lane], cfg: Config, *, show_all: bool = False) -> Roster:
    """The lanes of ``lanes`` the default table lists, with the counts and footer of the rest."""
    pool = list(lanes) if show_all else [ln for ln in lanes if ln.state != S.GONE]
    gone = len(lanes) - len(pool)
    cap, locked = _row_cap(cfg, show_all)
    if cap > 0 and len(pool) > cap:
        kept = sorted(pool, key=lambda ln: (_rank(ln), ln.name))[:cap]
        more = len(pool) - cap
    else:
        kept, more = pool, 0
    shown = tuple(sorted(kept, key=lambda ln: ln.name))
    notes = []
    if gone:
        notes.append(
            f"{gone} gone (no event or heartbeat for lanes.ghost_after_s={cfg.lanes.ghost_after_s}s): "
            "`ddflow lanes --all` (MCP: `ddflow_lanes all=true`) lists them"
            + (" up to the row cap" if locked else "")
        )
    if more:
        how = (
            "--all cannot lift the cap here ([output].allow_full = false)"
            if locked
            else "everything: `ddflow lanes --all` (MCP: `ddflow_lanes all=true`)"
        )
        notes.append(
            f"{more} more lane(s) not shown (cap [output].max_rows={cap}, working lanes first); {how}"
        )
    footer = "\n".join(f"[{n}]" for n in notes)
    return Roster(shown=shown, gone=gone, more=more, footer=footer)
