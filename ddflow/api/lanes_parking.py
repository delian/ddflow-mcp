"""`ddflow lanes parked|park|discard` and `lanes resume <parked item>` (DX-park-record).

`parked` lists the open parks (resume-ready first) and `resume <item>` on a parked item answers
its derived brief: both read-only, neither starts a lane. `park` and `discard` are a person's two
acts on a lane's work, each one logged event: a park ends the lease and keeps the worktree and
branch, a discard gives parked work up and needs a reason. The rules are `services/parking.py`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import outcome as O
from ..services import leases as _leases
from ..services import parking as PK
from ..services.lanes.safe import safe

#: The views of parked work; `resume` joins them for an item that is parked.
VIEWS = ("parked", "park", "discard")


def split_text(text: str) -> tuple[str, str]:
    """``(restore, reason)`` of a ``text`` argument that may start with ``restore=KIND[:TARGET] ``
    (an MCP caller has no separate restore parameter; the command line has `--restore`)."""
    head, _, rest = text.partition(" ")
    kind = head[len("restore=") :].partition(":")[0]
    if head.startswith("restore=") and kind in PK.KINDS:  # a reason may start with those words
        return head[len("restore=") :], rest.strip()
    return "", text.strip()


def _act(repo: Path, view: str, item: str, extra: tuple[str, str], ctx: tuple, data: dict):
    reason, restore = extra
    log, st, agent = ctx
    if not item:
        return O.failed("lanes", f"`ddflow lanes {view} <item>` names the item", **data)
    try:
        if view == "discard":
            PK.discard(log, st, item, reason, by=agent)
            return O.ok(
                "lanes", **{**data, "text": f"{safe(item)}: parked work discarded ({safe(reason)})"}
            )
        it = st.items.get(item)
        if it is None or it.lease is None or not it.lease.worktree:
            return O.failed("lanes", f"{safe(item)} holds no lease with a worktree to park", **data)
        kind, _, target = (restore or PK.OPERATOR).partition(":")
        rs = PK.Restore(
            kind, target if kind != PK.TIME else "", target if kind == PK.TIME else ""
        ).checked()
        tree = PK.measure(repo, it.lease.worktree, it.base)
        # the lease ends and the park lands in one step, under the log's lock
        _leases.expire(log, item, reason or "parked", cause="person", restore=rs, tree=tree)
    except PK.ParkError as exc:
        return O.failed("lanes", str(exc), **data)
    return O.ok("lanes", **{**data, "text": f"{safe(item)} parked"})


def _view(data: dict[str, Any], st, cfg, at: float, view: str, item: str, repo: Path):
    rows = PK.queue(st, cfg, at)
    data["parked"] = [{**r, "standing": s.state, "why": s.why} for r, s in rows]
    if view == "resume":
        row = PK.parked_of(st)[item]
        tree = PK.measure(repo, row["worktree"])
        data["brief"] = data["text"] = PK.brief(st, cfg, row, at, tree)
        stand = next((s for r, s in rows if r["item"] == item), None)
        operator = row["restore"]["kind"] == PK.OPERATOR
        data["resume"] = {
            "item": item,
            "eligible": bool(stand and (stand.ready or operator)),
            "reason": stand.why if stand else "not waiting to be resumed",
            "command": f"ddflow claim {safe(item)}",
        }
        return O.ok("lanes", **data)
    old = [r["item"] for r in PK.overdue(st, cfg, at)]
    data["text"] = PK.render(rows, at, old=old, advised=PK.resume_ready(st, cfg, at))
    if not rows:
        return O.nothing("lanes", "no lane is parked", **data)
    return O.ok("lanes", **data)


def outcome(
    repo: Path, view: str, lane: str, extra: tuple[str, str], data: dict[str, Any], ctx: tuple
) -> O.Outcome | None:
    """The answer of a park view, or None for every other view. ``extra`` is ``(reason,
    restore)``, ``ctx`` is ``(log, cfg, st, at, agent)``."""
    log, cfg, st, at, agent = ctx
    if view not in VIEWS and not (view == "resume" and lane in PK.parked_of(st)):
        return None
    if view in ("park", "discard"):
        return _act(repo, view, lane, extra, (log, st, agent), data)
    return _view(data, st, cfg, at, view, lane, repo)
