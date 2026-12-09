"""User-run agent sessions of known harnesses, as read-only rows (HYB-co-visibility).

A person may run an agent of a harness ddflow also launches lanes of, on the same host. ddflow
did not start it and never controls it, but the control session must not start a duplicate on
the item or the files such a session works on. This finds those sessions by a process scan
(a snapshot of the process table from `adapters/procscan`, same user): a process whose command name is one a harness descriptor declares in
``[detect] process_names``. Nothing is written, signalled or read from the session's own
files (its home, config, database, auth): the row is the pid, the harness, the working
directory and, when a live lease's worktree contains that directory, the item it works on.

A process that is a ddflow lane (a registered lane or supervisor pid, or a descendant of one)
or an ancestor of this process (the control session itself) is not external. A child of a
process of the same harness is the same session. A host without a readable process
table gives no rows and `ddflow lanes` says so (`external_note`).
"""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from ...adapters.procscan import ProcInfo

#: Longest parent chain walked (a bound, never a loop on a corrupt table).
_DEPTH = 64
#: Non-option words after an interpreter that may name the script.
_SCRIPT_WORDS = 3
#: Default interpreter name patterns whose first script argument names the program (a Node agent
#: shows as `node`); `[lanes] external_runners` changes them.
RUNNERS = ("node", "bun", "deno", "python*")


#: What `ddflow lanes` says, and does next, on a host that has no readable process table.
UNAVAILABLE = (
    "not available here (no readable process table); on the host that runs the agents list them "
    "yourself (`ps -u $USER -o pid,comm,args`) or run `ddflow lanes` there, and check `ddflow "
    "lanes owners` before claiming an item another session may hold"
)


@dataclass(frozen=True)
class External:
    harness: str
    pid: int
    cwd: str = ""
    item: str = ""  #: the item whose live lease's worktree holds ``cwd`` ("" = none claimed)
    holder: str = ""  #: that lease's holder

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def _names(p: ProcInfo, runners: Sequence[str]) -> list[str]:
    """The names a process answers to, most specific first: its command name, its program, then
    (for an interpreter) the first few words that are not options, in order. An option's separate
    value cannot be told from the script, so such a word may name the process by mistake: the
    row is informational and read-only, and the earlier word wins."""
    out = [p.comm.lower()]
    if p.argv:
        first = Path(p.argv[0]).name.lower()
        out.append(first)
        if any(fnmatch.fnmatchcase(first, r.lower()) for r in runners):
            words = [a for a in p.argv[1:] if not a.startswith("-")]
            out += [Path(w).name.lower() for w in words[:_SCRIPT_WORDS]]
    return out


def _is_ddflow(p: ProcInfo, runners: Sequence[str]) -> bool:
    """ddflow's own process: the program is `ddflow`, or an interpreter runs it (`python -m ddflow`,
    `python /path/ddflow`). A session that merely has `ddflow` as an argument is not."""
    if not p.argv:
        return False
    first = Path(p.argv[0]).name.lower()
    if first == "ddflow":
        return True
    if not any(fnmatch.fnmatchcase(first, r.lower()) for r in runners):
        return False
    rest = list(p.argv[1:])
    if rest[:1] == ["-m"]:
        return Path(rest[1]).name.lower() == "ddflow" if len(rest) > 1 else False
    words = [a for a in rest if not a.startswith("-")]
    return bool(words) and Path(words[0]).name.lower() == "ddflow"


def _harness_of(p: ProcInfo, wanted: Mapping[str, str], runners: Sequence[str]) -> str:
    """The harness a process is a session of ("" = none): the first of its names a descriptor
    declares; ddflow itself is never one."""
    if _is_ddflow(p, runners):
        return ""
    return next((wanted[n] for n in _names(p, runners) if n in wanted), "")


def _below(by_pid: Mapping[int, ProcInfo], pid: int, roots: set[int]) -> bool:
    """Whether ``pid`` is in ``roots`` or has an ancestor in it."""
    for _ in range(_DEPTH):
        if pid in roots:
            return True
        if pid not in by_pid:
            return False
        pid = by_pid[pid].ppid
    return False


def _ancestors(by_pid: Mapping[int, ProcInfo], pid: int) -> set[int]:
    out: set[int] = set()
    while pid in by_pid and pid not in out and len(out) < _DEPTH:
        out.add(pid)
        pid = by_pid[pid].ppid
    return out


def scan(
    names: Mapping[str, Iterable[str]],
    procs: Iterable[ProcInfo],
    *,
    own_pid: int,
    own_uid: int,
    skip_pids: Iterable[int] = (),
    runners: Sequence[str] = RUNNERS,
    limit: int = 50,
) -> list[External]:
    """The processes of ``own_uid`` in ``procs`` whose command name is one of ``names`` (harness
    id -> declared process names), pid order, at most ``limit``. ``skip_pids`` (live lane roots)
    and everything below them are left out, as are the control session (the harness process among
    this process's ancestors) and its helpers. An unrelated session that only shares a non-harness
    ancestor (pid 1) with this process is listed.
    """
    wanted = {n.lower(): h for h, ns in names.items() for n in ns if n}
    by_pid = {p.pid: p for p in procs}
    roots, own = set(skip_pids), _ancestors(by_pid, own_pid)
    found: dict[int, str] = {}
    for pid, p in by_pid.items():
        if p.uid != own_uid or _below(by_pid, pid, roots):
            continue
        hit = _harness_of(p, wanted, runners)
        if hit:
            found[pid] = hit
    # this session is the agent among our ancestors: it and its helpers are not external, but an
    # unrelated session that merely shares an ancestor (pid 1) with us is
    control = {pid for pid in own if pid in found}
    found = {pid: h for pid, h in found.items() if not _below(by_pid, pid, control)}
    # a child of a process of the same harness is the same session
    tops = [p for p in sorted(found) if found.get(by_pid[p].ppid) != found[p]]
    return [External(found[p], p, by_pid[p].cwd) for p in tops[: max(0, limit)]]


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
