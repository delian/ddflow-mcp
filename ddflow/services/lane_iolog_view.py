"""Reading a lane's io log for a restored or taking-over agent (RS-lane-io-log).

``read`` returns a bounded, filtered tail of the frames (from the end of the newest file back,
at most ``[lane_io] read_max_bytes`` bytes in all). ``render`` turns it into text within a token
budget: the head of the assignment, the newest frames that fit, what was left out counted, and the
path of the raw file to grep: a handoff view, never a raw replay. Every quoted line is fenced as
DATA (a lane's output is untrusted text). A frame written under an older owner epoch than the
lane's current one is marked ``fenced``: its owner was taken over.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..adapters import fsio
from ..config import Config
from ..config_sections.lane_io import LaneIoConfig
from ..core import clock as CK
from ..core import provenance as PV
from ..core.budget import approx_tokens, chars_for
from ..core.events import Event
from ..infra.log import EventLog
from . import lane_iolog as IO
from .lanes import owner as OW

ANCHOR_SOURCE = "lane-io-anchor"
_ANCHOR = re.compile(
    r"lane=(?P<lane>\S+) seq=(?P<seq>\d+) h=(?P<h>[0-9a-f]+)(?: ts=(?P<ts>[0-9.]+))?"
)
_HEAD_CHARS = 600
_FRAME_CHARS = 300
_CUT = "\n[cut to the token budget]"


@dataclass
class Read:
    frames: list[dict[str, Any]] = field(default_factory=list)
    more: int = 0  #: matching frames older than the ones returned
    truncated: bool = False  #: older bytes exist that the read bound kept it from reading
    files: int = 0


def _rows(path: Path, budget: int) -> tuple[list[dict[str, Any]], int, bool]:
    """(frames of ``path`` oldest first, bytes read, whether older bytes were left): its last
    ``budget`` bytes, a part-line at the cut and a torn last line dropped."""
    try:
        if path.is_symlink() or not path.is_file():
            return [], 0, False
        rows, left = IO.tail_rows(path, budget)
    except OSError:
        return [], 0, False
    out = []
    for raw in rows:
        got = IO.parse_frame(raw)
        if got is not None and isinstance(got.get("seq"), int):
            out.append(got)
    return out, (budget if left else sum(len(r) + 1 for r in rows)), left


def _match(f: dict[str, Any], since: int, kinds: Sequence[str], needle: str) -> bool:
    if f["seq"] <= since:
        return False
    if kinds and f.get("kind") not in kinds and f.get("dir") not in kinds:
        return False
    return not needle or needle in str(f.get("data", "")).lower()


def read(
    folder: Path,
    *,
    tail: int = 40,
    since: int = 0,
    kinds: Sequence[str] = (),
    grep: str = "",
    read_bytes: int | None = None,
    current_epoch: int = 0,
) -> Read:
    """The last ``tail`` frames that match (newer than ``since``, of one of ``kinds`` -- a kind or
    a direction -- and holding ``grep``, any case), oldest first, reading at most ``read_bytes``
    bytes from the end. A frame of an epoch older than ``current_epoch`` gets ``fenced``."""
    left = LaneIoConfig().read_max_bytes if read_bytes is None else read_bytes
    needle = grep.lower()
    got = Read()
    matched: list[dict[str, Any]] = []
    for path in reversed(IO.segment_paths(folder)):
        if left <= 0:
            got.truncated = True
            break
        rows, used, more = _rows(path, left)
        if used or rows:
            got.files += 1
        left -= used
        matched[:0] = [f for f in rows if _match(f, since, kinds, needle)]
        if more:
            got.truncated = True
            break
    keep = max(0, tail)
    got.more = max(0, len(matched) - keep)
    got.frames = [dict(f) for f in (matched[-keep:] if keep else [])]
    if current_epoch:
        for f in got.frames:
            if isinstance(f.get("epoch"), int) and f["epoch"] < current_epoch:
                f["fenced"] = True
    return got


def first_prompt(folder: Path, window: int = 131_072) -> dict[str, Any] | None:
    """The oldest ``in`` frame still on disk (the assignment), read from the start of the oldest
    file that has one; None when it was rotated away or never written."""
    for path in IO.segment_paths(folder):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            chunk = fsio.read_head_nofollow(path, window)
        except OSError:
            continue
        for raw in chunk.split(b"\n")[:-1]:
            got = IO.parse_frame(raw)
            if got and got.get("dir") == "in":
                return got
        return None  # the oldest file has no prompt: a later one is not the assignment
    return None


def _fence(lane: str, ident: str, text: str) -> str:
    return PV.fence("lane-io", ident, text, PV.Origin(PV.AGENT, lane, "io.jsonl"), inline=False)


def _line(f: dict[str, Any]) -> str:
    mark = " FENCED(old owner)" if f.get("fenced") else ""
    flags = (" cut" if f.get("cut") else "") + (" redacted" if f.get("red") else "")
    text = str(f.get("data", "")).replace("\n", "\\n")
    if len(text) > _FRAME_CHARS:
        text = text[:_FRAME_CHARS] + "..."
    ts = CK.fmt_time(float(f.get("ts") or 0))
    return f"{f['seq']} {ts} {f.get('dir')}/{f.get('kind')}{flags}{mark}: {text}"


def anchors_of(events: Iterable[Event], lane: str, not_before: float = 0.0) -> dict[int, str]:
    """(seq -> hash) the committed log holds for ``lane``'s io log: a note while the lane runs and
    one when it ends. A note made before ``not_before`` (the time of the oldest frame on disk)
    belongs to an older log of the same lane name and is left out. The newest note of a seq wins."""
    out: dict[int, str] = {}
    for e in events:
        if e.kind != "session.note" or e.data.get("source") != ANCHOR_SOURCE:
            continue
        m = _ANCHOR.search(str(e.data.get("text") or ""))
        if not m or m["lane"] != lane:
            continue
        if m["ts"] and float(m["ts"]) < not_before:
            continue
        out[int(m["seq"])] = m["h"]
    return out


def anchor_text(lane: str, seq: int, h: str, ts: float) -> str:
    """The note text that records the head of a lane's log: lane, seq, hash and the time of the note
    (a reader leaves out notes older than the oldest frame on disk: another log of the same name)."""
    return f"lane={lane} seq={seq} h={h} ts={ts:.3f}"


def owner_of(repo: Path, cfg: Config, lane: str) -> tuple[str, int, list[Event]] | None:
    """(session, epoch, events): the lane's current owner record and the log it came from
    (("", 0, events) for a lane with no owner record); None when the event log cannot be read."""
    try:
        events = EventLog(repo, "lane-io", log_cfg=cfg.log).read_all()
        rec = OW.latest(events).get(lane)
    except (OSError, ValueError):
        return None
    return (rec.session, rec.epoch, events) if rec is not None else ("", 0, events)


def for_launch(repo: Path, cfg: Config, lane: str) -> IO.Spec | IO.Refused | None:
    """The io log spec a launch of ``lane`` puts on its ``LaunchSpec``: None when the log is off,
    ``Refused`` (with why) when its work directory cannot be used, else the writer's spec stamped
    with the lane's current owner and epoch."""
    if not cfg.lane_io.enabled:
        return None
    owner = owner_of(repo, cfg, lane)
    if owner is None:  # not stamped with a guess: the fence needs the real owner and epoch
        return IO.Refused(
            "the event log could not be read, so the lane's owner and epoch are unknown"
        )
    return IO.spec_for(repo, cfg, lane, owner=owner[0], epoch=owner[1])


def _head_block(lane: str, head: dict[str, Any] | None, cap: int) -> list[str]:
    if head is None:
        return ["assignment: not on disk (rotated away, or the lane was given none)"]
    text = str(head.get("data", ""))
    cut = len(text) > cap
    return [
        f"assignment (seq {head['seq']}{', cut here' if cut else ''}):",
        _fence(lane, f"{lane}#{head['seq']}", text[:cap] + ("..." if cut else "")),
    ]


def _header(lane: str, path: Path, verdict: IO.Verdict | None) -> str:
    head = f"lane {PV.clean(lane)}: io log {path}"
    if verdict is None:
        return head + " -- chain not checked (--check walks it)"
    if not verdict.ok:
        probs = "; ".join(f"{p.kind} at seq {p.seq}" for p in verdict.problems[:5])
        return head + f" -- CHAIN PROBLEM: {probs or verdict.stopped}"
    head += f" -- chain ok, {verdict.frames} frames (seq {verdict.first_seq}-{verdict.last_seq})"
    return head + ("; older frames were rotated away" if verdict.cut_at_start else "")


def _fit(got: Read, budget: int) -> list[str]:
    """The newest frames that fit ``budget`` characters, oldest first."""
    shown: list[str] = []
    for f in reversed(got.frames):
        ln = _line(f)
        if budget - len(ln) - 1 < 0:
            break
        budget -= len(ln) + 1
        shown.append(ln)
    shown.reverse()
    return shown


def render(
    folder: Path,
    lane: str,
    *,
    tail: int,
    max_tokens: int,
    current_epoch: int,
    since: int = 0,
    kinds: Sequence[str] = (),
    grep: str = "",
    read_bytes: int | None = None,
    verdict: IO.Verdict | None = None,
) -> str:
    """The lane's log as text of about ``max_tokens`` tokens: a header, the assignment, the newest
    frames that fit (``tail`` at most), what was left out counted, and the raw file's path.
    ``verdict`` (``lane_iolog.verify``, when the chain was checked) is shown in the header."""
    path = folder / IO.FILE
    if not any(p.exists() for p in IO.segment_paths(folder)):
        return (
            f"no io log for lane {PV.clean(lane)}: {folder} holds none (it was not launched by "
            "ddflow, ran before the log existed, or `[lane_io] enabled` is off). A harness "
            "subagent's own transcript is read with the transcript reader, not here."
        )
    got = read(
        folder, tail=tail, since=since, kinds=kinds, grep=grep, read_bytes=read_bytes,
        current_epoch=current_epoch,
    )  # fmt: skip
    fixed = PV.DATA_RULE + "\n" + _header(lane, path, verdict)
    foot = f"raw file (grep it, never replay it): {path}"
    total = chars_for(max_tokens)
    budget = total - len(fixed) - len(foot) - 120
    block: list[str] = []
    if not (grep or kinds):
        asg = first_prompt(folder)
        if asg is not None and asg["seq"] > since:
            block = _head_block(lane, asg, min(_HEAD_CHARS, max(80, total // 6)))
        elif asg is None:
            block = _head_block(lane, None, 0)
        budget -= sum(len(x) for x in block)
    shown = _fit(got, budget)

    def assemble() -> str:
        left = len(got.frames) - len(shown) + got.more
        note = f"{len(shown)} frames shown"
        if left:
            note += f", {left} older left out (raise tail or max_tokens, or grep the raw file)"
        if got.truncated:
            note += "; older bytes were not read (read bound)"
        body = _fence(lane, lane, "\n".join(shown)) if shown else "(no frame matches)"
        return "\n".join([fixed, *block, note + ":", body, foot])

    text = assemble()
    while (
        len(text) > total and shown
    ):  # fences and notes cost more than the estimate: drop the oldest
        shown.pop(0)
        text = assemble()
    if len(text) > total:  # a budget smaller than the header itself: cut, and say so
        text = text[: max(0, total - len(_CUT))] + _CUT
    return text


__all__ = [
    "ANCHOR_SOURCE",
    "Read",
    "anchor_text",
    "anchors_of",
    "approx_tokens",
    "first_prompt",
    "owner_of",
    "read",
    "render",
]
