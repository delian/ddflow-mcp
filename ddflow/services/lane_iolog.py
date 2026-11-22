"""The durable per-lane input and output log: what a launched lane was told and what it said (RS-lane-io-log).

A restart kills every lane and wipes /tmp. The lane's own record, kept in its durable work directory
(``.ddflow/local/work/<lane>/io.jsonl``, see ``workdir``), is what a restored or taking-over agent
reads to see what the lane saw and said, without replaying raw output into its context
(``lane_iolog_view`` renders it within a token budget).

One JSON object per line, a FRAME::

    {v, seq, ts, lane, dir, kind, owner, epoch, data, red?, cut?, prev, h}

``dir`` is ``in`` (what ddflow sent: the prompt), ``out`` (stdout, stderr) or ``meta`` (start, exit,
and the markers this module writes: ``marker`` and ``truncated``). ``seq`` counts from 1 without a
gap. ``prev`` is the previous frame's ``h`` and ``h`` the sha256 of ``prev`` and this frame without
``h``: an edited, removed or reordered frame breaks the chain at that frame, and a frame cut off at
the end of the file is a torn tail. ``owner`` and ``epoch`` are the control session that launched the
lane and its epoch (RS-owner-epoch); a reader marks the frames of an older epoch as fenced.

Everything is bounded and private (rule r-bounded-everything): a frame holds at most
``[lane_io] max_frame_chars`` characters (a longer line is cut and says so), a file at most
``max_bytes`` (then it rotates; past ``max_segments`` files the oldest goes, with a visible
``truncated`` marker frame, and the chain carries on), a read at most ``read_max_bytes``. Files are
0600 and the directory 0700; a symlink is never followed. Text is redacted BEFORE it is written
(the exact secret values the launcher injected, then the session's secret patterns); a text that
cannot be redacted is replaced, never written raw. One writer per lane: a second concurrent one
breaks the chain, which verify reports.

Only what ddflow launches itself is captured (the headless driver). Harness subagents are covered
by the transcript reader (``transcripts``), a separate read-only source.
"""

from __future__ import annotations

import contextlib
import json
import re
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ..adapters import fsio
from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.digest import hasher
from ..config import Config
from ..config_sections.lane_io import LaneIoConfig
from ..core.redact.engine import mask_secrets
from ..core.redact_errors import PatternError
from ..core.secret_shapes import session_secret_patterns
from . import workdir as WD

FILE = "io.jsonl"
VERSION = 1
#: Characters held back when an unfinished line is cut at the frame size, so a secret that straddles
#: the cut is whole in the next frame and redacted there.
_HOLD = 256
_MIN_SECRET = 4  #: shorter injected values are not redacted by value (a 1-3 character value would mangle text)
_HASH_HEX = 32
_UNREDACTABLE = "[frame dropped: its text could not be redacted]"


@dataclass(frozen=True)
class Spec:
    """Everything one lane's writer needs; built by ``spec_for`` from the ``[lane_io]`` knobs."""

    lane: str
    dir: Path
    max_bytes: int
    max_segments: int
    max_frame_chars: int
    retention_days: int
    patterns: tuple[str, ...] = field(default=(), repr=False)
    secrets: tuple[str, ...] = field(
        default=(), repr=False
    )  #: exact values to remove (never shown)
    owner: str = ""
    epoch: int = 0
    read_max_bytes: int = (
        8_388_608  #: ``[lane_io] read_max_bytes``: how far a recovery read may reach
    )


@dataclass(frozen=True)
class Refused:
    """No log is kept (the lane still runs); ``reason`` says why."""

    reason: str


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


def _seg(folder: Path, n: int) -> Path:
    return folder / (FILE if n == 0 else f"io.{n}.jsonl")


def canon(body: dict) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def chain_hash(prev: str, body: dict) -> str:
    return hasher((prev + "\n" + canon(body)).encode()).hexdigest()[:_HASH_HEX]


def _variants(value: str) -> list[str]:
    """The forms a secret value can take in a text: itself and its JSON-escaped form, and for a
    value of several lines (a key file) each of its lines too: text reaches the log a line at a
    time, so the whole value never appears in one frame."""
    out = [value]
    esc = json.dumps(value)[1:-1]
    if esc != value:
        out.append(esc)
    if "\n" in value:
        out.extend(ln.strip() for ln in value.splitlines() if len(ln.strip()) >= _MIN_SECRET)
    return out


def tail_bytes(path: Path, n: int) -> tuple[bytes, int]:
    """(the last ``n`` bytes of ``path``, the file size); never follows a symlink."""
    return fsio.read_tail_nofollow(path, n)


def parse_frame(line: bytes) -> dict | None:
    try:
        got = json.loads(line)
    except ValueError:
        return None
    return got if isinstance(got, dict) else None


class IoLog:
    """The writer of one lane's log. Thread-safe: the stdout and stderr readers share it."""

    def __init__(self, spec: Spec, fd: int, seq: int, prev: str) -> None:
        self.spec = spec
        self._fd = fd
        self._seq = seq
        self._prev = prev
        self._size = fsio.fd_size(fd)
        self._lock = threading.RLock()
        self._pending: dict[tuple[str, str], str] = {}
        # longest first: a shorter value that is a prefix of a longer one must not leave its tail
        self._secrets = tuple(
            sorted(
                {v for s in spec.secrets if len(s) >= _MIN_SECRET for v in _variants(s)},
                key=lambda v: (-len(v), v),
            )
        )
        self.closed = False
        self.failed = (
            ""  #: why the log stopped (a write error): later frames are dropped, the lane goes on
        )
        self._staged: tuple[int, str] = (seq, prev)
        self._anchor: Callable[[int, str], None] | None = None
        self._anchor_every = 0.0
        self._anchored_at = CLOCK.wall()
        self._longest = max((len(v) for v in self._secrets), default=0)

    def set_anchor(self, hook: Callable[[int, str], None], every_s: float) -> None:
        """Call ``hook(seq, hash)`` at most every ``every_s`` seconds while frames are written (the
        committed log's pointer to the head, so a tail cut off after a crash is detectable); 0 = never."""
        with self._lock:
            self._anchor, self._anchor_every = hook, float(every_s)
            self._anchored_at = CLOCK.wall()

    # -- redaction ----------------------------------------------------------------------------

    def redact(self, text: str) -> tuple[str, int]:
        """(clean text, how many redactions): the injected values first, then the patterns. A text
        that cannot be redacted becomes a fixed placeholder, never the raw text."""
        n = 0
        try:
            runs = self._secret_runs(text)  # overlapping secrets are one stretch: replaced whole
            if runs:
                pieces, at = [], 0
                for start, end in runs:
                    pieces += [text[at:start], "[REDACTED]"]
                    at = end
                text = "".join(pieces) + text[at:]
                n = len(runs)
            text, m = mask_secrets(text, self.spec.patterns)
        except (PatternError, re.error):
            return _UNREDACTABLE, 1
        return text, n + m

    # -- appending ----------------------------------------------------------------------------

    def head(self) -> tuple[int, str]:
        """(last seq, its hash): the anchor of the chain so far."""
        with self._lock:
            return self._seq, self._prev

    def frame(self, direction: str, kind: str, text: str) -> int:
        """Append one frame (redacted, cut to the frame size); its seq, 0 when the log is closed."""
        clean, red = self.redact(text if isinstance(text, str) else str(text))
        cap = self.spec.max_frame_chars
        cut = max(0, len(clean) - cap)
        return self._append(direction, kind, clean[:cap], red, cut)

    def feed(self, direction: str, kind: str, chunk: str) -> None:
        """Text that arrives in pieces: a frame per finished line. An unfinished line waits for its
        end; one longer than a frame goes out in frame-sized pieces that never end inside an injected
        secret or a word, keeping the last characters back so a secret across the join is whole when
        it is redacted."""
        if not chunk:
            return
        with self._lock:
            if self.closed or self.failed:
                return
            key = (direction, kind)
            buf = self._pending.get(key, "") + chunk
            cap = self.spec.max_frame_chars
            while True:
                nl = buf.find("\n")
                if (
                    nl >= 0
                ):  # a finished line (cut to a frame by `frame` after it is redacted whole)
                    self.frame(direction, kind, buf[:nl])
                    buf = buf[nl + 1 :]
                    continue
                if len(buf) <= cap:
                    break
                cut = self._cut_point(buf, cap)
                self.frame(direction, kind, buf[:cut])
                buf = buf[cut:]
            self._pending[key] = buf

    def _cut_point(self, buf: str, cap: int) -> int:
        """Where an unfinished line longer than a frame is split: at most ``cap`` characters go out,
        at least ``hold`` stay back (more than the longest injected secret), the split is moved to a
        space when one is in reach, and never lands inside an occurrence of an injected secret (the
        piece then ends before the run of secrets that covers it, or holds all of that run when it
        starts the line: it is redacted whole)."""
        hold = min(cap - 1, max(_HOLD, self._longest + 1))
        cut = min(len(buf) - hold, cap)
        gap = max(buf.rfind(" ", 0, cut), buf.rfind("\t", 0, cut))
        if gap > cut // 2:
            cut = gap + 1
        for start, end in self._secret_runs(buf):
            if start < cut < end:
                cut = start if start > 0 else end
                break
        return max(1, cut)

    def _secret_runs(self, buf: str) -> list[tuple[int, int]]:
        """The stretches of ``buf`` covered by occurrences of injected secrets, overlapping ones
        merged, in order: a cut inside one would leave part of a secret in a frame of its own."""
        spans: list[tuple[int, int]] = []
        for secret in self._secrets:
            at = buf.find(secret)
            while at >= 0:
                spans.append((at, at + len(secret)))
                at = buf.find(secret, at + 1)
        spans.sort()
        runs: list[tuple[int, int]] = []
        for start, end in spans:
            if runs and start < runs[-1][1]:
                runs[-1] = (runs[-1][0], max(runs[-1][1], end))
            else:
                runs.append((start, end))
        return runs

    def flush(self) -> None:
        """Write what is waiting for a line end (a last line without one)."""
        with self._lock:
            waiting, self._pending = self._pending, {}
            for (direction, kind), text in waiting.items():
                if text:
                    self.frame(direction, kind, text)

    def close(self) -> None:
        with self._lock:
            if self.closed:
                return
            self.flush()
            self.closed = True
            fsio.close_fd(self._fd)

    def finish(self, text: str) -> bool:
        """Write what is waiting, then ONE ``exit`` frame carrying ``text``, then close: all under
        the lock, so two callers racing to end the lane write one exit frame between them. False
        when the log was already closed (the other caller did it)."""
        with self._lock:
            if self.closed:
                return False
            self.flush()
            self.frame("meta", "exit", text)
            self.close()
            return True

    def _append(self, direction: str, kind: str, data: str, red: int, cut: int) -> int:
        with self._lock:
            if self.closed or self.failed:
                return 0
            try:
                line, body_seq = self._line(direction, kind, data, red, cut)
                if self._size and self._size + len(line) > self.spec.max_bytes:
                    self._rotate()
                    line, body_seq = self._line(direction, kind, data, red, cut)
                self._write(line)
            except (
                OSError
            ) as exc:  # a full disk must not stop the lane: the log stops, with a reason
                self.failed = f"io log stopped: {exc.strerror or exc}"
                return 0
            self._maybe_anchor()
            return body_seq

    def _maybe_anchor(self) -> None:
        if self._anchor is None or self._anchor_every <= 0:
            return
        now = CLOCK.wall()
        if now - self._anchored_at < self._anchor_every:
            return
        self._anchored_at = now
        with contextlib.suppress(Exception):  # the committed log is not this log's to break
            self._anchor(self._seq, self._prev)

    def _line(self, direction: str, kind: str, data: str, red: int, cut: int) -> tuple[bytes, int]:
        """The next frame as a line, computed from the current chain head (committed by `_write`)."""
        seq = self._seq + 1
        body: dict = {
            "v": VERSION,
            "seq": seq,
            "ts": round(CLOCK.wall(), 3),
            "lane": self.spec.lane,
            "dir": direction,
            "kind": kind,
            "owner": self.spec.owner,
            "epoch": self.spec.epoch,
            "data": data,
            "prev": self._prev,
        }
        if red:
            body["red"] = red
        if cut:
            body["cut"] = cut
        h = chain_hash(self._prev, body)
        self._staged = (seq, h)
        return (canon({**body, "h": h}) + "\n").encode(), seq

    def _write(self, line: bytes) -> None:
        self._size += fsio.write_all(self._fd, line)
        self._seq, self._prev = self._staged

    # -- rotation -----------------------------------------------------------------------------

    def _rotate(self) -> None:
        """Close the active file as ``io.1.jsonl`` (older ones move up), delete what is past
        ``max_segments`` and say so in a ``truncated`` marker that opens the new active file."""
        folder, keep = self.spec.dir, self.spec.max_segments
        dropped_frames, dropped_bytes, first, last = 0, 0, 0, 0
        oldest = _seg(folder, keep - 1)
        if keep == 1:
            oldest = _seg(folder, 0)
        if oldest.is_file() and not oldest.is_symlink():
            dropped_frames, dropped_bytes, first, last = _census(oldest)
            oldest.unlink()
        for n in range(keep - 2, -1, -1):
            src, dst = _seg(folder, n), _seg(folder, n + 1)
            if src.is_file() and not src.is_symlink() and keep > 1:
                src.replace(dst)
        fsio.close_fd(self._fd)
        self._fd = _open_active(_seg(folder, 0))
        self._size = 0
        if dropped_frames:
            note = (
                f"dropped {dropped_frames} frames (seq {first}-{last}, {dropped_bytes} bytes) "
                f"with the oldest log file: the cap is {self.spec.max_bytes} bytes a file, "
                f"{keep} files; the chain goes on"
            )
            line, _ = self._line("meta", "truncated", note, 0, 0)
            self._write(line)


def _census(path: Path) -> tuple[int, int, int, int]:
    """(frames, bytes, first seq, last seq) of a file about to be deleted (one bounded pass)."""
    frames, first, last = 0, 0, 0
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            for raw in fh:
                got = parse_frame(raw)
                if got is None or not isinstance(got.get("seq"), int):
                    continue
                frames += 1
                first = first or got["seq"]
                last = got["seq"]
    except OSError:
        return 0, 0, 0, 0
    return frames, size, first, last


def _open_active(path: Path) -> int:
    return fsio.open_append_nofollow(path, 0o600)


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


def _last_frame(folder: Path, window: int, limit: int) -> tuple[int, str] | str:
    """(seq, hash) of the newest complete frame in the log, (0, "") for an empty one, or why it
    cannot be read. Looks at the newest non-empty file only, through its last ``window`` bytes,
    doubling the window up to ``limit`` while no whole frame is in it (frames written under a larger
    ``max_frame_chars`` are longer than this writer's window). A torn tail is not a frame."""
    for path in reversed(segment_paths(folder)):
        try:
            if path.is_symlink():
                return f"{path} is a symlink"
            if not path.exists() or path.stat().st_size == 0:
                continue
            span = window
            while True:
                rows, left = tail_rows(path, span)
                if rows or not left or span >= limit:
                    break
                span = min(limit, span * 2)
        except OSError as exc:
            return f"cannot read {path}: {exc.strerror or exc}"
        if not rows:
            if left:
                return f"{path} holds no complete frame in its last {span} bytes"
            continue  # only a torn tail: the file holds no frame
        got = parse_frame(rows[-1])
        if got and isinstance(got.get("seq"), int) and isinstance(got.get("h"), str):
            return got["seq"], got["h"]
        return f"the last frame of {path} is unreadable: move the log aside"
    return 0, ""


def _plain_folder(folder: Path) -> Refused | None:
    """Make ``folder`` (0700) and check it is a plain directory, never a link; None when it is."""
    if folder.is_symlink():
        return Refused(f"{folder} is a symlink: a lane log is never followed out of its folder")
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.is_symlink() or not folder.is_dir():
            return Refused(f"{folder} is not a plain directory")
        folder.chmod(0o700)  # a directory made earlier under a looser umask is made private too
    except OSError as exc:
        return Refused(f"cannot create {folder}: {exc.strerror or exc}")
    return None


def _cut_torn(active: Path, window: int, limit: int) -> int | Refused:
    """Cut a half-written last line off ``active``; the bytes cut (0 when the file ends whole). The
    last line end is looked for in a window that doubles up to ``limit`` (a frame written under a
    larger ``max_frame_chars`` is longer than this writer's window)."""
    if not active.exists():
        return 0
    span = window
    while True:
        data, size = tail_bytes(active, span)
        if not data or data.endswith(b"\n"):
            return 0
        idx = data.rfind(b"\n")
        if idx >= 0 or size <= len(data) or span >= limit:
            break
        span = min(limit, span * 2)
    if idx < 0 and size > len(data):
        return Refused(f"{active} ends in more than {span} bytes without a line end")
    cut_at = size - len(data) + idx + 1 if idx >= 0 else 0
    fsio.truncate_nofollow(active, cut_at)
    return size - cut_at


def open_log(spec: Spec) -> IoLog | Refused:
    """Open (creating it, 0700/0600) the log of ``spec.lane``; ``Refused`` when it cannot be kept
    safely (a symlink, an unreadable tail, no permission). A torn tail left by a writer that died
    is cut off and recorded in a marker frame; the chain and the sequence go on."""
    if spec.max_bytes <= 0:
        return Refused("[lane_io] max_bytes is 0: no log is kept")
    if (bad := _plain_folder(spec.dir)) is not None:
        return bad
    active = spec.dir / FILE
    if active.is_symlink():
        return Refused(f"{active} is a symlink: not followed")
    window = 8 * spec.max_frame_chars + 4096
    try:
        last = _last_frame(spec.dir, window, spec.read_max_bytes)
        if isinstance(last, str):  # nothing is cut before the log is known to be openable
            return Refused(last)
        torn = _cut_torn(active, window, spec.read_max_bytes)
        if isinstance(torn, Refused):
            return torn
        fd = _open_active(active)
    except OSError as exc:
        return Refused(f"cannot open {active}: {exc.strerror or exc}")
    log = IoLog(spec, fd, last[0], last[1])
    if torn:
        log.frame(
            "meta",
            "marker",
            f"torn tail of {torn} bytes dropped: the writer before this one stopped in a frame",
        )
    return log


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


# -- retention --------------------------------------------------------------------------------


def prune(root: Path, *, retention_days: int, now: float, limit: int = 2000) -> int:
    """Delete the log files under ``root`` (one folder per lane) whose last write is older than
    ``retention_days``; the count deleted. 0 days keeps all. Looks at ``limit`` folders at most and
    never follows a symlink."""
    if retention_days <= 0:
        return 0
    cutoff = now - retention_days * 86_400.0
    gone = seen = 0
    try:
        folders = [p for p in root.iterdir() if p.is_dir() and not p.is_symlink()]
    except OSError:
        return 0
    for folder in folders:
        seen += 1
        if seen > limit:
            break
        for path in segment_paths(folder, limit=1000):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    gone += 1
            except OSError:
                continue
    return gone


# -- building a spec --------------------------------------------------------------------------


def spec_for(
    repo: Path,
    cfg: Config,
    lane: str,
    *,
    owner: str = "",
    epoch: int = 0,
    secrets: Iterable[str] = (),
) -> Spec | Refused | None:
    """The writer spec of ``lane`` under ``repo``'s work directory, from ``[lane_io]``; None when
    the log is off, ``Refused`` (with why) when its work directory cannot be used. Also prunes the
    other lanes' logs older than ``retention_days``."""
    io = cfg.lane_io
    if not io.enabled or io.max_bytes <= 0:
        return None
    got = WD.ensure(repo, cfg, lane)
    if not got.ok or got.path is None:
        return Refused(got.reason)
    root = got.path.parent
    with contextlib.suppress(OSError):
        prune(root, retention_days=int(io.retention_days), now=CLOCK.wall())
    return Spec(
        lane=lane,
        dir=got.path,
        max_bytes=int(io.max_bytes),
        max_segments=int(io.max_segments),
        max_frame_chars=int(io.max_frame_chars),
        retention_days=int(io.retention_days),
        read_max_bytes=int(io.read_max_bytes),
        patterns=tuple(session_secret_patterns(cfg.session, cfg.log.redact_builtin_shapes)),
        secrets=tuple(secrets),
        owner=owner,
        epoch=int(epoch),
    )
