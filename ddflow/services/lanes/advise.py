"""Concrete moves for the coordinator. Printed, never run: this module has no side effect."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any

import ddflow.services.lanes.states as S

from ...core.flowcontrol import Decision
from .ended import move_for
from .ledger import Lane
from .safe import safe

#: Urgency order of the kinds: lost work first, then stalls, then spare capacity.
KINDS = ("resume", "check", "stall", "idle", "over-limit")


@dataclass(frozen=True)
class Move:
    kind: str
    text: str
    lanes: tuple[str, ...] = ()
    command: str = ""  #: the line the operator or a Routine runs; never run here

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["lanes"] = list(self.lanes)
        return d


def _classed(lane: Lane) -> Move:
    """The move for a lane whose run left a `lane.ended` record: the class names the move."""
    name, item, tree = safe(lane.name), safe(lane.item), safe(lane.worktree)
    sentence, command = move_for(lane.end_class, name, safe(lane.end_reset))
    return Move(
        "resume",
        f"lane {name} stopped ({lane.end_class}) with {item} unfinished"
        + (f" in {tree}" if tree else "")
        + f": {sentence}",
        (name,),
        command,
    )


def _plain(lane: Lane) -> Move:
    """The move for a lane whose run left no end record."""
    name, item, tree = safe(lane.name), safe(lane.item), safe(lane.worktree)
    brief = f"ddflow lanes brief {name}"
    command = lane.resume_step or brief
    if lane.state in S.UNFINISHED:
        why = safe(
            lane.remedy
            or ("reason unknown" if lane.state == S.STOPPED_UNKNOWN else "its session ended")
        )
        text = f"lane {name} stopped ({why}) with {item} unfinished"
        text += f" in {tree}" if tree else ""
    else:
        text = f"lane {name}" + (f" on {item}" if item else "") + " needs a resume"
    if command == brief:
        text += (
            "; no harness descriptor carries a spawn line yet, so start a session yourself and "
            "give it the lane brief as its first prompt"
        )
    return Move("resume", text, (name,), command)


def _resume(lane: Lane) -> Move:
    """How it stopped decides the move; what it waits for with no waker is added to the text."""
    classed = lane.end_class and lane.state in S.UNFINISHED
    move = _classed(lane) if classed else _plain(lane)
    return replace(move, text=f"{move.text}; {lane.no_waker}") if lane.no_waker else move


def _checks(lanes: Sequence[Lane]) -> list[Move]:
    """A lane that waits while it cannot be told whether a supervisor wakes it: look first, a
    resume could start a second session on the same work."""
    return [
        Move(
            "check",
            f"lane {safe(ln.name)}: cannot tell what wakes it: {ln.no_waker}; make sure that no "
            "supervisor or wait runs it before you resume it",
            (safe(ln.name),),
            "ddflow spawn status",
        )
        for ln in lanes
        if ln.waker_unknown
    ]


def _stalls(lanes: Sequence[Lane]) -> list[Move]:
    """One move per blocked item, naming the lane that holds what it needs."""
    seen: dict[str, tuple[str, str, str]] = {}
    for ln in lanes:
        for s in ln.stalls:
            seen.setdefault(s.item, (safe(s.holder), safe(s.held_item), safe(s.detail)))
    out = []
    for raw, (holder, held_item, detail) in sorted(seen.items()):
        item = safe(raw)
        waiting = tuple(safe(ln.name) for ln in lanes if any(s.item == raw for s in ln.stalls))
        who = f"lane {holder}" if holder else "a lease"
        out.append(
            Move(
                "stall",
                f"{item} is blocked by {who} ({held_item}: {detail}); idle: {', '.join(waiting)}."
                f" Ask {holder or 'the holder'} to finish, narrow its globs, or release",
                waiting,
                f"ddflow wait --item {item}",
            )
        )
    return out


def _idle(lanes: Sequence[Lane]) -> list[Move]:
    idle = [ln for ln in lanes if ln.state == S.IDLE_READY]
    names = tuple(safe(ln.name) for ln in idle)
    if not names:
        return []
    ready = tuple(dict.fromkeys(safe(i) for ln in idle for i in ln.ready))  # union, in order
    shown = ", ".join(ready[:5])
    return [
        Move(
            "idle",
            f"{len(names)} lane(s) idle while {len(ready)} item(s) are ready ({shown}): "
            f"{', '.join(names)}",
            names,
            "ddflow next",
        )
    ]


def _over(lanes: Sequence[Lane], limit: Decision | None) -> list[Move]:
    if limit is None:
        return []
    active = [safe(ln.name) for ln in lanes if ln.state in S.ACTIVE]
    if len(active) <= limit.limit:
        return []
    return [
        Move(
            "over-limit",
            f"{len(active)} lanes are working but the parallelism limit is {limit.limit} "
            f"({limit.mode}; {limit.reason}): do not start another, let one finish",
            tuple(active),
        )
    ]


def advise(lanes: Sequence[Lane], limit: Decision | None, *, max_moves: int) -> list[Move]:
    """The moves, most urgent first, at most ``max_moves``."""
    moves = [
        _resume(ln)
        for ln in lanes
        if ln.resume_step or (ln.state in S.UNFINISHED and not ln.waker_unknown)
    ]
    moves += _checks(lanes) + _stalls(lanes) + _idle(lanes) + _over(lanes, limit)
    return moves[: max(0, max_moves)]
