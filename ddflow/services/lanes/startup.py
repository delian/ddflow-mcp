"""A lane that hangs at STARTUP (fix-B-kilo-run-startup-hang): what counts as a sign of life, and
the evidence kept when there is none.

Seen live: a client sometimes made no model request and no hook call until its caller's timeout
killed it. The supervisor stops such a lane after ``[lanes].run_start_s`` and starts it again at
most ``run_start_retries`` times, so ``Probe`` answers ``quiet`` only when NOTHING shows that the
client did anything a second start would repeat. What it cannot read is ``busy``, never ``quiet``.

Ports and adapters: the processes and their sockets through `adapters.proc`, the clock and the
stop are the caller's; the evidence is one private file in the lane registry's directory."""

from __future__ import annotations

import io
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...adapters import proctree as PT
from ...adapters.fs import walk
from ...infra import fsio
from ..lane_iolog import redact_secrets, secret_values
from ..swarm import lanehooks_guard as GD
from . import registry as REG

SEEN, BUSY, QUIET = "seen", "busy", "quiet"

#: Bounds of one evidence file: processes listed, client log files quoted, characters kept of each,
#: and directory entries looked at to find them (a lane home can hold a package cache).
_PROCESSES, _LOG_FILES, _TAIL_CHARS, _WALK_ENTRIES = 64, 3, 16_000, 20_000


def can_judge(stream_rules: bool, blocking_hook: bool) -> bool:
    """Whether a tool the client runs would show: in its stream, or as the guard's mark. A client
    with neither is never judged at startup (a restart could repeat what went unseen)."""
    return stream_rules or blocking_hook


def open_connections(pid: int) -> int | None:
    """How many TCP connections leave the lane's processes; None when that cannot be read."""
    got = PT.tree_connections(pid)
    return None if got is None else len(got)


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


@dataclass
class Probe:
    """``seen``: the client did something (a line of output, the guard's mark, an entry in the
    lane's event log: a hook or a ddflow call). ``busy``: a connection is open (a client prints
    nothing while its model request is pending) or the connections cannot be read. ``quiet``:
    neither. Stream events are the watchdog's own (`Watchdog.touch`)."""

    handle: Any
    pid: int
    mark: Path | None
    laid: int | None
    log: Path
    size: int
    connections: Callable[[int], int | None]

    @classmethod
    def begin(
        cls,
        *,
        handle: Any,
        pid: int,
        mark: Path | None,
        laid: int | None,
        log: Path,
        connections: Callable[[int], int | None] = open_connections,
    ) -> Probe:
        """``log`` is the lane agent's own shard, measured now (after the launch wrote its notes)."""
        return cls(handle, pid, mark, laid, log, _size(log), connections)

    def client_acted(self) -> bool:
        """What only the client changes: still true to ask after it ended (ddflow's own notes about
        the end go to the lane's log, so that is not asked here)."""
        if getattr(self.handle, "unread", 0):
            return True
        return self.mark is not None and GD.marked(self.mark, self.laid)

    def __call__(self) -> str:
        if self.client_acted() or _size(self.log) != self.size:
            return SEEN
        n = self.connections(self.pid)
        return BUSY if n is None or n else QUIET


def _client_logs(home: Path) -> list[Path]:
    """The newest ``*.log`` files under the lane's private home (the client's own logs)."""
    found: list[tuple[float, Path]] = []
    looked = 0
    for folder, _dirs, files in walk(home):
        looked += len(files) + 1
        for name in files:
            p = Path(folder) / name
            if name.endswith(".log") and p.is_file() and not p.is_symlink():  # never a FIFO
                try:
                    found.append((p.stat().st_mtime, p))
                except OSError:
                    continue
        if looked >= _WALK_ENTRIES:
            break
    return [p for _, p in sorted(found, reverse=True)[:_LOG_FILES]]


def _tail(path: Path, secrets: tuple[str, ...], patterns: tuple[str, ...]) -> str:
    """The end of one log, redacted BEFORE it is cut (a cut never splits a secret into the text)."""
    try:
        with path.open("rb") as f:
            start = max(0, f.seek(0, io.SEEK_END) - 4 * _TAIL_CHARS)
            f.seek(start)
            raw = f.read()
    except OSError as exc:
        return f"(unreadable: {type(exc).__name__})"
    if start:  # the first line read is a fragment: a secret cut in two would not be recognised
        raw = raw.partition(b"\n")[2]
    clean, _ = redact_secrets(raw.decode("utf-8", "replace"), secrets, patterns)
    return clean[-_TAIL_CHARS:]


def keep_evidence(
    repo: Path,
    lane: str,
    *,
    pid: int,
    home: Path,
    secrets: tuple[str, ...],
    patterns: tuple[str, ...],
    said: str,
) -> Path:
    """Write ``<lane>.hang-<n>.txt`` (0600) while the client still runs: the processes and what each
    waits in, the ports its connections go to, and the end of its own logs. Returns the file."""
    kept = REG.directory(repo).glob(f"{lane}{REG.HANG_INFIX}*.txt")
    numbers = (p.stem.rpartition("-")[2] for p in kept)
    n = 1 + max((int(x) for x in numbers if x.isdigit()), default=0)
    path = REG.directory(repo) / f"{lane}{REG.HANG_INFIX}{n}.txt"
    tree = PT.tree_states(pid, limit=_PROCESSES) if pid > 0 else None
    ports = PT.tree_connections(pid)
    lines = [
        f"lane {lane}: {said}",
        "",
        "processes (never their command lines):",
        *(tree if tree is not None else ["not readable here"]),
        "",
        "open connections leaving the lane, by remote port: "
        + ("not readable here" if ports is None else ", ".join(map(str, ports)) or "none"),
    ]
    logs = _client_logs(home)
    for p in logs:
        text = _tail(p, secret_values(secrets), patterns)
        lines += ["", f"--- client log {p.relative_to(home)} (end) ---", text]
    if not logs:
        lines += ["", "no client log file under the lane's home"]
    path.parent.mkdir(parents=True, exist_ok=True)
    fsio.atomic_write(path, "\n".join(lines) + "\n", mode=0o600)
    return path
