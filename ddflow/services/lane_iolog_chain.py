"""Frames, the hash chain and its verification: the reading half of the lane io log (RS-lane-io-log).

The writer (``lane_iolog``) appends frames; everything here only reads them: where the files are
(``segment_paths``), how a frame is hashed (``chain_hash``), bounded no-follow reads (``tail_bytes``,
``tail_rows``), and ``verify``, which walks the whole log and checks each frame, the sequence, the chain
and the anchors the committed log holds. ``lane_iolog`` re-exports these names.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..adapters import fsio
from ..adapters.digest import hasher
from ..config_sections.lane_io import LaneIoConfig

FILE = "io.jsonl"
_HASH_HEX = 32


@dataclass(frozen=True)
class Problem:
    kind: str  #: torn_tail | bad_line | bad_hash | bad_chain | gap | oversized | symlink
    seq: int
    detail: str


@dataclass(frozen=True)
class Verdict:
    ok: bool
    frames: int = 0
    first_seq: int = 0
    last_seq: int = 0
    head: str = ""
    problems: tuple[Problem, ...] = ()
    cut_at_start: bool = False  #: older frames were dropped by rotation: the chain starts later
    files: int = 0
    stopped: str = ""  #: why reading stopped early, "" when it did not


def segment_paths(folder: Path, limit: int = 64) -> list[Path]:
    """The log files of ``folder``, OLDEST first (``io.<n>.jsonl`` high to low, then ``io.jsonl``)."""
    rotated: list[tuple[int, Path]] = []
    try:
        for p in folder.glob("io.*.jsonl"):
            mid = p.name[3:-6]
            if mid.isdigit():
                rotated.append((int(mid), p))
    except OSError:
        return []
    rotated.sort(key=lambda t: -t[0])
    return [p for _n, p in rotated[-limit:]] + [folder / FILE]


def canon(body: dict) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def chain_hash(prev: str, body: dict) -> str:
    return hasher((prev + "\n" + canon(body)).encode()).hexdigest()[:_HASH_HEX]


def tail_bytes(path: Path, n: int) -> tuple[bytes, int]:
    """(the last ``n`` bytes of ``path``, the file size); never follows a symlink."""
    return fsio.read_tail_nofollow(path, n)


def parse_frame(line: bytes) -> dict | None:
    try:
        got = json.loads(line)
    except ValueError:
        return None
    return got if isinstance(got, dict) else None


def tail_rows(path: Path, window: int) -> tuple[list[bytes], bool]:
    """(the whole lines in the last ``window`` bytes of ``path``, whether older bytes were left):
    a part-line at the start of the window is dropped (a line that starts exactly at the window
    is whole: the byte before it is a line end), and so is the piece after the last line end (a
    torn tail, or nothing)."""
    want = window + 1
    data, size = tail_bytes(path, want)
    left = size > window
    if left:
        whole = data[:1] == b"\n"
        data = data[1:]
        rows = data.split(b"\n")
        if not whole and len(rows) > 1:
            rows = rows[1:]
        elif not whole:
            rows = []
    else:
        rows = data.split(b"\n")
    if rows:
        rows.pop()
    return [r for r in rows if r.strip()], left


# -- verification -----------------------------------------------------------------------------


class _Walk:
    """The state of one pass over a log: the last seq and hash, the problems so far."""

    def __init__(self, want: Mapping[int, str]) -> None:
        self.want = want
        self.problems: list[Problem] = []
        self.frames = self.first = self.last_seq = self.files = 0
        self.prev_h = ""
        self.started = False
        self.cut_at_start = False
        self.stopped = ""
        self.seen: dict[int, str] = {}

    def bad(self, kind: str, seq: int, detail: str) -> None:
        self.problems.append(Problem(kind, seq, detail))

    def frame(self, got: dict) -> None:
        seq = got["seq"]
        body = {k: v for k, v in got.items() if k != "h"}
        if not self.started:
            self.started, self.first, self.cut_at_start = True, seq, seq > 1
        else:
            if seq != self.last_seq + 1:
                self.bad("gap", seq, f"seq {seq} follows {self.last_seq}")
            if got.get("prev") != self.prev_h:
                self.bad("bad_chain", seq, "prev is not the hash of the frame before")
        if chain_hash(str(got.get("prev", "")), body) != got["h"]:
            self.bad("bad_hash", seq, "the frame's hash does not match its content")
        self.frames += 1
        self.last_seq, self.prev_h = seq, got["h"]
        if seq in self.want:
            self.seen[seq] = got["h"]

    def file(self, path: Path, limit: int) -> bool:
        """Walk one file; False when the walk must stop (a file past the read bound)."""
        try:
            if path.is_symlink():
                self.bad("symlink", self.last_seq + 1, f"{path.name} is a symlink")
                return True
            if not path.exists():
                return True
            data, size = tail_bytes(path, limit)
        except OSError as exc:
            self.bad("bad_line", self.last_seq + 1, f"cannot read {path.name}: {exc}")
            return True
        self.files += 1
        if size > limit:
            self.bad("oversized", self.last_seq + 1, f"{path.name} is {size} bytes")
            self.stopped = f"{path.name} is past the read bound of {limit} bytes"
            return False
        rows = data.split(b"\n")
        tail = rows.pop()  # "" when the file ends with a line end
        if tail.strip():
            self.bad(
                "torn_tail",
                self.last_seq + 1,
                f"{path.name} ends in {len(tail)} bytes without a line end",
            )
        for raw in rows:
            if raw.strip():
                self._row(raw, path.name)
        return True

    def _row(self, raw: bytes, name: str) -> None:
        got = parse_frame(raw)
        if got is None or not isinstance(got.get("seq"), int) or not isinstance(got.get("h"), str):
            self.bad("bad_line", self.last_seq + 1, f"{name}: a line that is not a frame")
        else:
            self.frame(got)

    def anchors(self) -> None:
        """Compare the committed log's anchors with the walk. Not when the walk stopped early (the
        log's end was not reached, so "ahead" or "missing" would be a guess). An anchor older than the
        first kept frame was rotated away; one inside the kept range whose frame is absent is a splice."""
        if self.stopped:
            return
        if (
            not self.started
        ):  # no frame at all: every anchor points at frames the log no longer holds
            for seq in sorted(self.want):
                self.bad("anchor_ahead", seq, "the log holds no frame")
            return
        for seq, want in sorted(self.want.items()):
            if seq > self.last_seq:
                self.bad("anchor_ahead", seq, f"the log ends at seq {self.last_seq}")
            elif seq < self.first:
                continue
            elif seq not in self.seen:
                self.bad("anchor_missing", seq, "the anchored frame is not in the log")
            elif self.seen[seq] != want:
                self.bad("anchor_mismatch", seq, "the hash recorded in the event log differs")


def verify(
    folder: Path, *, read_bytes: int | None = None, anchors: Mapping[int, str] | None = None
) -> Verdict:
    """Walk the whole log (oldest file first) and check each frame: it parses, its seq follows,
    its ``prev`` is the last hash and its ``h`` is the hash of its own content; a file that ends
    without a line end is a torn tail. Reads at most ``read_bytes`` per file (default
    ``[lane_io] read_max_bytes``); a file past it stops the walk and says so. ``anchors`` are
    (seq -> hash) pairs the committed log recorded when the lane ended: a hash that differs is
    ``anchor_mismatch``, a seq past the end of the log ``anchor_ahead`` (the tail was cut off), a
    seq inside the kept range with no such frame ``anchor_missing``; one older than the kept frames
    was rotated away and is not a problem. A folder with no log is ``ok``
    with zero frames."""
    limit = LaneIoConfig().read_max_bytes if read_bytes is None else read_bytes
    walk = _Walk(anchors or {})
    for path in segment_paths(folder):
        if not walk.file(path, limit):
            break
    walk.anchors()
    return Verdict(
        ok=not walk.problems and not walk.stopped,
        frames=walk.frames,
        first_seq=walk.first,
        last_seq=walk.last_seq,
        head=walk.prev_h,
        problems=tuple(walk.problems),
        cut_at_start=walk.cut_at_start,
        files=walk.files,
        stopped=walk.stopped,
    )


def first_ts(folder: Path) -> float:
    """The time of the oldest frame still on disk (0.0 when there is none): an anchor recorded
    before it belongs to an older log of the same lane name and is not compared."""
    for path in segment_paths(folder):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            line = fsio.read_head_nofollow(path, 1 << 20).split(b"\n", 1)[0]
        except OSError:
            continue
        got = parse_frame(line)
        if got is not None:
            ts = got.get("ts")
            return float(ts) if isinstance(ts, (int, float)) else 0.0
        return 0.0
    return 0.0
