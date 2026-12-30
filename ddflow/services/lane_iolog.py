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
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from ..adapters import fsio
from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..core.redact.engine import mask_secrets
from ..core.redact_errors import PatternError
from ..core.secret_shapes import session_secret_patterns
from . import workdir as WD
from .lane_iolog_chain import (
    FILE,
    Problem,
    Verdict,
    canon,
    chain_hash,
    first_ts,
    parse_frame,
    segment_paths,
    tail_bytes,
    tail_rows,
    verify,
)

LAYOUT = 1  #: the frame layout
#: Characters held back when an unfinished line is cut at the frame size, so a secret that straddles
#: the cut is whole in the next frame and redacted there.
_HOLD = 256
_MIN_SECRET = 4  #: shorter injected values are not redacted by value (a 1-3 character value would mangle text)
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


def _seg(folder: Path, n: int) -> Path:
    return folder / (FILE if n == 0 else f"io.{n}.jsonl")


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


def secret_values(values: Iterable[str]) -> tuple[str, ...]:
    """Every form of the injected values to remove, longest first: a shorter value that is a prefix
    of a longer one must not leave its tail."""
    return tuple(
        sorted(
            {v for s in values if len(s) >= _MIN_SECRET for v in _variants(s)},
            key=lambda v: (-len(v), v),
        )
    )


def _secret_runs(buf: str, secrets: tuple[str, ...]) -> list[tuple[int, int]]:
    """The stretches of ``buf`` covered by occurrences of injected secrets, overlapping ones
    merged, in order: a cut inside one would leave part of a secret in a frame of its own."""
    spans: list[tuple[int, int]] = []
    for secret in secrets:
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


def redact_secrets(
    text: str, secrets: tuple[str, ...], patterns: tuple[str, ...]
) -> tuple[str, int]:
    """(clean text, how many redactions): the injected values (`secret_values`) first, then the
    patterns. A text that cannot be redacted becomes a fixed placeholder, never the raw text."""
    n = 0
    try:
        runs = _secret_runs(text, secrets)  # overlapping secrets are one stretch: replaced whole
        if runs:
            pieces, at = [], 0
            for start, end in runs:
                pieces += [text[at:start], "[REDACTED]"]
                at = end
            text = "".join(pieces) + text[at:]
            n = len(runs)
        text, m = mask_secrets(text, patterns)
    except (PatternError, re.error):
        return _UNREDACTABLE, 1
    return text, n + m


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
        self._secrets = secret_values(spec.secrets)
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
        """``redact_secrets`` with this lane's injected values and patterns."""
        return redact_secrets(text, self._secrets, self.spec.patterns)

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
        for start, end in _secret_runs(buf, self._secrets):
            if start < cut < end:
                cut = start if start > 0 else end
                break
        return max(1, cut)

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
            "v": LAYOUT,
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


__all__ = [
    "FILE",
    "IoLog",
    "Problem",
    "Refused",
    "Spec",
    "Verdict",
    "canon",
    "chain_hash",
    "first_ts",
    "open_log",
    "parse_frame",
    "prune",
    "segment_paths",
    "spec_for",
    "tail_bytes",
    "tail_rows",
    "verify",
]
