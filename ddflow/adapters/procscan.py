"""The process table as data: the one place that reads ``/proc`` (HYB-co-visibility).

``snapshot`` lists the processes of one user with their parent, command name, argv and working
directory; ``own_uid`` says whose that is. A host without a procfs-shaped table (macOS, Windows,
a container with no host ``/proc``) gives an empty snapshot and ``available`` is false, so the
caller can say so instead of showing nothing silently. A process that vanishes while the table
is read is left out. Nothing is written, signalled or read from a process's own files (home,
config, database, auth): only ``stat``, ``cmdline``, ``status`` and the ``cwd`` link.

A fake is a directory laid out the same way (``tests/test_coresident_visibility.py``); the
service (`services/lanes/external`) takes the snapshot as plain data and never touches the
filesystem.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from .ports import port

DEFAULT_ROOT = "/proc"
_PPID_AT = 1  #: the parent pid's index among the stat fields after the command name
_UID_AT = 1  #: the real uid's index on the status `Uid:` line


@dataclass(frozen=True)
class ProcInfo:
    pid: int
    ppid: int
    comm: str
    argv: tuple[str, ...]
    uid: int
    cwd: str = ""


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _uid_of(status: str) -> int:
    for line in status.splitlines():
        parts = line.split()
        if parts[:1] == ["Uid:"] and len(parts) > _UID_AT:
            return int(parts[_UID_AT])
    return -1


def available(root: Path | str = DEFAULT_ROOT) -> bool:
    """Whether a procfs-shaped process table is readable here."""
    return (Path(root) / "self" / "stat").is_file() or any(
        p.name.isdigit() for p in _children(Path(root))
    )


def _children(root: Path) -> list[Path]:
    try:
        return list(root.iterdir())
    except OSError:
        return []


def own_uid(root: Path | str = DEFAULT_ROOT) -> int:
    """The user id of this process (-1 when the table cannot say)."""
    return _uid_of(_read(Path(root) / "self" / "status"))


def _one(root: Path, pid: int) -> tuple[int, str, tuple[str, ...], int] | None:
    stat = _read(root / str(pid) / "stat")
    head, _, tail = stat.rpartition(")")  # the comm may hold spaces and parentheses
    fields = tail.split()
    if not head or len(fields) <= _PPID_AT:
        return None
    try:
        ppid = int(fields[_PPID_AT])
        raw = (root / str(pid) / "cmdline").read_bytes()
    except (ValueError, OSError):
        return None
    argv = tuple(a.decode("utf-8", "replace") for a in raw.split(b"\0") if a)
    return ppid, head.partition("(")[2], argv, _uid_of(_read(root / str(pid) / "status"))


def _cwd(root: Path, pid: int) -> str:
    try:
        return str((root / str(pid) / "cwd").readlink())
    except OSError:
        return ""


def snapshot(root: Path | str = DEFAULT_ROOT, *, uid: int | None = None) -> list[ProcInfo]:
    """Every readable process, pid order; the working directory only of ``uid``'s (default: this
    user's), so another user's table rows carry no path."""
    base = Path(root)
    me = own_uid(base) if uid is None else uid
    out = []
    for pid in sorted(int(p.name) for p in _children(base) if p.name.isdigit()):
        got = _one(base, pid)
        if got is not None:
            out.append(ProcInfo(pid, *got, cwd=_cwd(base, pid) if got[3] == me else ""))
    return out


@port
@runtime_checkable
class ProcTable(Protocol):
    """The host's process table. Home: `ddflow.adapters.procscan` (`SystemProcTable`); fake
    `FakeProcTable`."""

    def available(self) -> bool:
        """Whether a readable process table exists here."""

    def own_uid(self) -> int:
        """This process's user id (-1 when unknown)."""

    def snapshot(self) -> list[ProcInfo]:
        """Every readable process, pid order; working directories only for this user's."""


class SystemProcTable:
    """The default adapter: a procfs-shaped directory (``/proc``, or a fake tree in a test)."""

    def __init__(self, root: Path | str = DEFAULT_ROOT) -> None:
        self.root = Path(root)

    def available(self) -> bool:
        return available(self.root)

    def own_uid(self) -> int:
        return own_uid(self.root)

    def snapshot(self) -> list[ProcInfo]:
        return snapshot(self.root)


DEFAULT = SystemProcTable()
