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


def lanes_log(
    repo: Path, lane: str, cfg: Config, events: list, args: Mapping[str, Any] = NO_ARGS
) -> O.Outcome:
    """`view=log`: the lane's io log, bounded. ``args``: tail, since, kind, grep, max_tokens, check."""
    io = cfg.lane_io
    tail = int(args.get("tail") or io.tail)
    cap = int(args.get("max_tokens") or io.max_tokens)
    since = int(args.get("since") or 0)
    check = bool(args.get("check"))
    kinds, grep = _kinds(args.get("kind") or ""), str(args.get("grep") or "")
    folder, why = _folder(repo, cfg, lane)
    base = wire_shape(view="log", lane=lane)
    if folder is None:
        return O.failed("lanes", why, **{**base, "text": why})
    rec = OW.latest(events).get(lane)
    epoch = rec.epoch if rec is not None else 0
    text = V.render(
        folder,
        lane,
        tail=max(1, tail),
        max_tokens=max(100, cap),
        current_epoch=epoch,
        since=since,
        kinds=kinds,
        grep=grep,
        read_bytes=int(io.read_max_bytes),
        check=check,
        anchors=V.anchors_of(events, lane) if check else None,
    )
    held = any(p.exists() for p in IO.segment_paths(folder))
    summary: dict[str, Any] = {"lane": lane, "path": str(folder / IO.FILE), "epoch": epoch, "held": held}
    if check and held:
        verdict = IO.verify(
            folder, read_bytes=int(io.read_max_bytes), anchors=V.anchors_of(events, lane)
        )
        summary.update(
            checked=True,
            ok=verdict.ok,
            frames=verdict.frames,
            first_seq=verdict.first_seq,
            last_seq=verdict.last_seq,
            problems=[{"kind": p.kind, "seq": p.seq} for p in verdict.problems[:5]],
        )
    base = wire_shape(view="log", lane=lane, text=text, log=summary)
    if not held:
        return O.nothing("lanes", text, **base)
    return O.ok("lanes", **base)
