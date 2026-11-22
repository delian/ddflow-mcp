"""`ddflow lanes log <lane>`: what a launched lane was told and said, for a restored agent (RS-lane-io-log).

Read-only: it renders the lane's io log (``services/lane_iolog``) within a token budget, so a
control agent that took the lane over sees the assignment and the last frames without a raw replay.
Frames written under an older owner epoch than the lane's current one are marked fenced. With
``check`` the whole hash chain is walked and compared with the head anchored in the committed log.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..config import Config
from ..core import outcome as O
from ..services import lane_iolog as IO
from ..services import lane_iolog_view as V
from ..services import workdir as WD
from ..services.lanes import owner as OW
from ..services.lanes.safe import safe
from .lanes_owner import wire_shape

#: Smallest `max_tokens` a read honours: the header and the fence cost about this much.
MIN_TOKENS = 100
#: The `lanes log` arguments, as the surface passes them.
NO_ARGS: Mapping[str, Any] = {}


def _folder(repo: Path, cfg: Config, lane: str) -> tuple[Path | None, str]:
    base, why = WD.root(repo, cfg)
    if base is None:
        return None, why
    if not lane.strip() or not WD._NAME.fullmatch(lane):
        return None, f"{safe(lane)!r} is not a lane name: letters, digits, . _ - (at most 80)"
    return base / lane, ""


def _kinds(text: str) -> tuple[str, ...]:
    return tuple(k.strip() for k in str(text or "").split(",") if k.strip())


def _bad_args(args: Mapping[str, Any]) -> str:
    """Why an argument cannot be honoured ("" when all can): a size cap too small to hold even the
    header is refused, not raised to a floor the caller did not ask for."""
    for name, floor in (("tail", 1), ("since", 0), ("max_tokens", MIN_TOKENS)):
        got = args.get(name)
        if got is None:
            continue
        try:
            if int(got) < floor:
                return f"{name} must be at least {floor}"
        except (TypeError, ValueError):
            return f"{name} must be a whole number, not {str(got)[:20]!r}"
    return ""


def _summary(
    lane: str, folder: Path, epoch: int, held: bool, verdict: IO.Verdict | None
) -> dict[str, Any]:
    """The machine-readable half of the answer: where the log is and, when the chain was walked, what it found."""
    out: dict[str, Any] = {
        "lane": lane,
        "path": str(folder / IO.FILE),
        "epoch": epoch,
        "held": held,
    }
    if verdict is not None:
        out.update(
            checked=True,
            ok=verdict.ok,
            frames=verdict.frames,
            first_seq=verdict.first_seq,
            last_seq=verdict.last_seq,
            problems=[{"kind": p.kind, "seq": p.seq} for p in verdict.problems[:5]],
        )
    return out


def lanes_log(
    repo: Path, lane: str, cfg: Config, events: list, args: Mapping[str, Any] = NO_ARGS
) -> O.Outcome:
    """`view=log`: the lane's io log, bounded. ``args``: tail, since, kind, grep, max_tokens, check."""
    io = cfg.lane_io
    base = wire_shape(view="log", lane=lane)
    if bad := _bad_args(args):
        return O.failed("lanes", bad, **{**base, "text": bad})
    folder, why = _folder(repo, cfg, lane)
    if folder is None:
        return O.failed("lanes", why, **{**base, "text": why})
    tail = int(args.get("tail") or io.tail)
    cap = int(args.get("max_tokens") or io.max_tokens)
    since = int(args.get("since") or 0)
    check = bool(args.get("check"))
    kinds, grep = _kinds(args.get("kind") or ""), str(args.get("grep") or "")
    held = any(p.exists() for p in IO.segment_paths(folder))
    verdict = None
    if check and held:
        anchors = V.anchors_of(events, lane, IO.first_ts(folder))
        verdict = IO.verify(folder, read_bytes=int(io.read_max_bytes), anchors=anchors)
    rec = OW.latest(events).get(lane)
    epoch = rec.epoch if rec is not None else 0
    text = V.render(
        folder,
        lane,
        tail=tail,
        max_tokens=cap,
        current_epoch=epoch,
        since=since,
        kinds=kinds,
        grep=grep,
        read_bytes=int(io.read_max_bytes),
        verdict=verdict,
    )
    summary = _summary(lane, folder, epoch, held, verdict)
    base = wire_shape(view="log", lane=lane, text=text, log=summary)
    if not held:
        return O.nothing("lanes", text, **base)
    if verdict is not None and not verdict.ok:  # a broken chain is a failure for a script too
        probs = (
            "; ".join(f"{p.kind} at seq {p.seq}" for p in verdict.problems[:5]) or verdict.stopped
        )
        return O.failed("lanes", f"io log of {safe(lane)} is not intact: {probs}", **base)
    return O.ok("lanes", **base)
