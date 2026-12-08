"""User-run agent sessions of known harnesses, as read-only rows (HYB-co-visibility).

A person may run an agent of a harness ddflow also launches lanes of, on the same host. ddflow
did not start it and never controls it, but the control session must not start a duplicate on
the item or the files such a session works on. This finds those sessions by a process scan
(``/proc``, same user): a process whose command name is one a harness descriptor declares in
``[detect] process_names``. Nothing is written, signalled or read from the session's own
files (its home, config, database, auth): the row is the pid, the harness, the working
directory and, when a live lease's worktree contains that directory, the item it works on.

A process that is a ddflow lane (a registered lane or supervisor pid, or a descendant of one)
or an ancestor of this process (the control session itself) is not external. A child of a
process of the same harness is the same session. Linux ``/proc`` only: elsewhere the scan finds
nothing (a recorded fallback, not a failure).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from ...adapters import proc as PROC

#: Interpreters whose first script argument names the program (a Node agent shows as `node`).
#: Longest parent chain walked (a bound, never a loop on a corrupt table).
_DEPTH = 64
_PPID_AT = 1  #: index of the parent pid in the stat fields after the command name
_RUNNERS = ("node", "bun", "deno", "python", "python3")


@dataclass(frozen=True)
class External:
    harness: str
    pid: int
    cwd: str = ""
    item: str = ""  #: the item whose live lease's worktree holds ``cwd`` ("" = none claimed)
    holder: str = ""  #: that lease's holder

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _uid_of(status: str) -> int:
    for line in status.splitlines():
        parts = line.split()
        if parts[:1] == ["Uid:"] and len(parts) > 1:
            return int(parts[1])
    return -1


def _proc_info(proc: Path, pid: int) -> tuple[int, str, list[str], int] | None:
    """(ppid, comm, argv, uid) of ``pid``, None when it is gone or unreadable."""
    stat = _read(proc / str(pid) / "stat")
    head, _, tail = stat.rpartition(")")
    fields = tail.split()
    if not head or len(fields) <= _PPID_AT:
        return None
    try:
        ppid = int(fields[_PPID_AT])
        raw = (proc / str(pid) / "cmdline").read_bytes()
    except (ValueError, OSError):
        return None
    uid = _uid_of(_read(proc / str(pid) / "status"))
    argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
    return ppid, head.partition("(")[2], argv, uid


def _names(comm: str, argv: Sequence[str]) -> set[str]:
    out = {comm.lower()}
    if argv:
        first = Path(argv[0]).name.lower()
        out.add(first)
        if first in _RUNNERS and len(argv) > 1 and not argv[1].startswith("-"):
            out.add(Path(argv[1]).name.lower())
    return out


def _table(root: Path) -> dict[int, tuple[int, str, list[str], int]]:
    """Every readable process: pid -> (ppid, comm, argv, uid)."""
    try:
        pids = sorted(int(p.name) for p in root.iterdir() if p.name.isdigit())
    except OSError:
        return {}
    info = {}
    for pid in pids:
        got = _proc_info(root, pid)
        if got is not None:
            info[pid] = got
    return info


def _below(info: Mapping[int, tuple[int, str, list[str], int]], pid: int, skip: set[int]) -> bool:
    """Whether ``pid`` is in ``skip`` or has an ancestor in it."""
    for _ in range(_DEPTH):
        if pid in skip:
            return True
        if pid not in info:
            return False
        pid = info[pid][0]
    return False


def _matches(
    info: Mapping[int, tuple[int, str, list[str], int]],
    me: int,
    wanted: Mapping[str, str],
    lane_roots: set[int],
    own: set[int],
):
    """pid -> harness for the processes of ``me`` named in ``wanted``, that are neither this
    session itself or its ancestors (``own``) nor below a lane root (``lane_roots``)."""
    found: dict[int, str] = {}
    for pid, (_ppid, comm, argv, owner) in info.items():
        if owner != me or pid in own or _below(info, pid, lane_roots):
            continue
        hit = next((wanted[n] for n in sorted(_names(comm, argv)) if n in wanted), "")
        if hit:
            found[pid] = hit
    return found


def _cwd(root: Path, pid: int) -> str:
    try:
        return str((root / str(pid) / "cwd").readlink())
    except OSError:
        return ""


def scan(
    names: Mapping[str, Iterable[str]],
    *,
    proc: Path | str = "/proc",
    uid: int | None = None,
    skip_pids: Iterable[int] = (),
    limit: int = 50,
) -> list[External]:
    """Processes of the current user whose command name is one of ``names`` (harness id ->
    declared process names), oldest pid first, at most ``limit``. ``skip_pids`` (live lane roots)
    and everything below them, and this process and its ancestors, are left out (only those
    pids themselves: an unrelated session sharing an ancestor with this one is listed)."""
    root = Path(proc)
    me = _uid_of(_read(root / "self" / "status")) if uid is None else uid
    wanted = {n.lower(): h for h, ns in names.items() for n in ns if n}
    info = _table(root)
    found = _matches(info, me, wanted, set(skip_pids), _ancestors(info, PROC.current_pid()))
    # a child of a process of the same harness is the same session
    tops = [p for p in sorted(found) if found.get(info[p][0]) != found[p]]
    return [External(found[p], p, _cwd(root, p)) for p in tops[: max(0, limit)]]


def _ancestors(info: Mapping[int, tuple[int, str, list[str], int]], pid: int) -> set[int]:
    out: set[int] = set()
    while pid in info and pid not in out and len(out) < _DEPTH:
        out.add(pid)
        pid = info[pid][0]
    return out


def attach_items(
    rows: Sequence[External], leases: Iterable[tuple[str, str, str]]
) -> list[External]:
    """Name the item each row works on: ``leases`` are live ``(item, worktree, holder)``; a row
    whose ``cwd`` is inside a worktree gets that lease's item and holder (the deepest tree wins)."""
    trees = sorted(((Path(w), i, h) for i, w, h in leases if w), key=lambda t: -len(t[0].parts))
    out = []
    for r in rows:
        cwd = Path(r.cwd) if r.cwd else None
        hit = next(((i, h) for w, i, h in trees if cwd and (cwd == w or w in cwd.parents)), None)
        out.append(External(r.harness, r.pid, r.cwd, *(hit or ("", ""))))
    return out


def render(rows: Sequence[External]) -> str:
    """The read-only section of `ddflow lanes`: one line per external session."""
    if not rows:
        return ""
    lines = ["EXTERNAL (user-run sessions ddflow did not start; read-only, no control):"]
    for r in rows:
        work = f" item {r.item} (lease {r.holder})" if r.item else ""
        lines.append(f"  {r.harness:<10} pid {r.pid:<8} {r.cwd or '-'}{work}")
    return "\n".join(lines)
