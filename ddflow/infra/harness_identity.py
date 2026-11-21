"""An identity declared with `ddflow_identify`, visible to the same harness's shell.

`ddflow_identify` names the agent on ONE MCP connection. The agent's shell commands --
`ddflow claim`, `ddflow heartbeat`, the git commit hook -- are other processes, and they
derived their own name from the working tree. One agent's claim and its heartbeat then
landed under two identities: the MCP heartbeat answered "no lease held", and the commit
hook refused the agent's own files (Bfad021e8d9).

Both kinds of process descend from the same harness: the MCP server is its child (via a
launcher such as `uv`, or a `sh -c` wrapper), the shell a descendant. So the
declaration is recorded against the harness -- the server's parent, and through any
launcher up to the first process that is not one -- keyed by pid AND start time, so a
reused pid never inherits it. A CLI run that names no identity (`--agent`,
`DDFLOW_AGENT`) takes the record of its nearest ancestor that has one; a server
restarted under the same harness starts with that harness's own record (`own`), so it
and the shell stay one agent.

Several agents share one harness tree, each in its own SESSION: the coordinator's
shells and a subagent's descend from the same harness process, so the pid key alone
hands the record to both (B015c4932be). A record written with a `scope` therefore
carries the declaring process's harness-session fingerprint on a marker line, and a
caller takes it only with the SAME fingerprint. A caller with no scope matches only an
untagged record -- one written before this change, or where no session was known -- so
an upgrade never splits an agent's declaration from its shell.

Records live in the repository's common `.git` directory: per repository, never
committed. Linux only (it reads /proc); elsewhere nothing is recorded and nothing is
found, and `declare` says so.

Every shell below the harness takes the name -- a subagent's too, unless it names its
own (`--agent`, `DDFLOW_AGENT`). That is the same rule as its MCP calls on the shared
connection, which carry the parent's identity unless they pass `as_agent`.
"""

from __future__ import annotations

import os
from pathlib import Path

from ..core.agentname import is_valid
from .fsio import atomic_write, file_lock, replace_text
from .paths import common_dir

#: Under the primary checkout's `.git`.
DIR = "ddflow-identity"

#: Processes that only start another: the harness is above them, not them.
LAUNCHERS = frozenset({"uv", "uvx", "pipx", "npx", "env"})

#: Shells are launchers only when they run a command or a script (`sh -c ...`,
#: `bash start.sh`). An INTERACTIVE one may be the harness, or the terminal above it,
#: and climbing past it would hand the name to every command typed there.
SHELLS = frozenset({"sh", "dash", "bash", "zsh"})

#: A record's second line starts with this: the declaring process's session fingerprint.
_SCOPE = "session:"

_MAX_DEPTH = 64


def _stat(pid: int) -> tuple[str, int, str] | None:
    """(comm, ppid, start time) of `pid`, or None when it cannot be read."""
    try:
        # Bytes, decoded leniently: a `comm` may be any bytes, cut mid-character.
        raw = Path(f"/proc/{pid}/stat").read_bytes().decode("utf-8", "replace")
    except OSError:
        return None
    # comm is in parentheses and may itself contain spaces or ')'.
    comm, _, rest = raw[raw.find("(") + 1 :].rpartition(")")
    fields = rest.split()
    try:
        return comm, int(fields[1]), fields[19]
    except (IndexError, ValueError):
        return None


def _dir(repo: Path | str) -> Path | None:
    """`<common git dir>/ddflow-identity`, from a primary checkout or a linked worktree.
    Read from the files git keeps, not asked of git: this runs on every CLI call in a
    worktree."""
    common = common_dir(repo, ask_git=False)
    return common / DIR if common else None


def scope_marker(scope: str) -> str:
    """The marker line a record carries for `scope`, distinguishing it from the name line
    (an agent name is always `is_valid`, so it never starts with `session:`)."""
    return _SCOPE + scope


def _read(f: Path) -> tuple[str, set[str]]:
    """(name, scope tags) of a record file. The name is the FIRST line; any later line
    starting with the scope prefix is a session tag, not part of the name."""
    lines = f.read_text(errors="replace").splitlines()
    name = lines[0].strip() if lines else ""
    tags = {ln[len(_SCOPE) :] for ln in lines[1:] if ln.startswith(_SCOPE)}
    return name, tags


def _matches(name: str, tags: set[str], scope: str) -> bool:
    """A record is taken by a caller of `scope` when it carries the SAME fingerprint, or
    carries none (a pre-scope record applies to everyone); a caller of no scope takes
    only an untagged one."""
    return is_valid(name) and (not tags or (bool(scope) and scope in tags))


def _mine(tags: set[str], scope: str) -> bool:
    """A record carrying ``tags`` is THIS caller's to write or withdraw when it is scoped to
    the same session, or when both are untagged (the shared namespace). Stricter than
    `_matches`: a READER takes an untagged record, but a WRITER owns one only untagged too.
    """
    return scope in tags if scope else not tags


def _gone(key: str) -> bool:
    """Has the process a record names DEFINITELY exited? Unsure is not gone."""
    pid, _, start = key.partition("-")
    if not pid.isdigit():
        return False
    if not Path(f"/proc/{pid}").exists():
        return Path("/proc/self").exists()  # no /proc at all says nothing
    st = _stat(int(pid))
    return st is not None and st[2] != start


#: Shell options that take a value, so the word after them is not a script.
_VALUED = frozenset({b"-o", b"+o", b"-O", b"+O", b"--rcfile", b"--init-file"})


def _wrapper_shell(pid: int) -> bool:
    """A shell running a command (`-c`, alone or bundled as `-lc`) or a script operand."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[1:]
    except OSError:
        return False
    skip = False
    for a in argv:
        if skip:
            skip = False
        elif a in _VALUED:
            skip = True
        elif a.startswith(b"-") and not a.startswith(b"--") and b"c" in a[1:]:
            return True
        elif a and not a.startswith((b"-", b"+")):
            return True
    return False


def _harness(pid: int) -> list[str]:
    """Record keys for `pid` and, while it is a launcher, its ancestors (at most 4)."""
    keys: list[str] = []
    for _ in range(4):
        st = _stat(pid) if pid > 1 else None
        if st is None:
            break
        comm, ppid, start = st
        keys.append(f"{pid}-{start}")
        if comm not in LAUNCHERS and not (comm in SHELLS and _wrapper_shell(pid)):
            break
        pid = ppid
    return keys


def _record(f: Path, key: str, agent: str, scope: str) -> str:
    """Write ``agent`` on one record `d/key`, or (``agent`` "") withdraw it. "" when it did,
    else a refusal naming the key and the agent still on it (Bf80dab81b4).

    A record still present names a LIVE process (`declare` already removed the exited
    ones). A fresh record is created exclusively, so the FIRST of two racing declares on
    one key atomically wins (check and create are one step); an existing record naming a
    DIFFERENT agent is another lane's live declaration on this shared key, and overwriting
    it would silently re-attribute that lane's leases and flag it "RUNNING with no live
    lease". Withdrawing removes only a record this caller PROVES it owns: one scoped to
    its own session, or — when the caller too is untagged — the shared untagged namespace.
    A scoped caller does not delete an untagged record, and no caller deletes a
    differently-scoped one."""
    tag = scope_marker(scope) + "\n" if scope else ""
    if agent:
        try:
            atomic_write(f, agent + "\n" + tag, exclusive=True, fsync=False)
        except FileExistsError:
            holder, tags = _read(f)
            if holder and holder != agent:
                return f"{key} still identifies {holder!r}"
            if not _mine(tags, scope):
                return f"{key} still identifies {holder!r}"
            replace_text(f, agent + "\n" + tag, fsync=False)
        return ""
    if f.exists():
        name, tags = _read(f)
        if name and not _mine(tags, scope):
            return f"{key} still identifies {name!r}"
    f.unlink(missing_ok=True)
    return ""


def declare(repo: Path | str, agent: str, scope: str = "") -> str:
    """Record `agent` for this process's harness; "" withdraws it. Never raises.

    `scope` is the declaring session's fingerprint; the record then applies to that
    session alone (`declared` with the same scope). Without one, the record is untagged
    and matches everyone, as before. Returns "" when it did, else why not -- which
    `ddflow_identify` reports, because a declaration the shell will not see is the
    original split, silently back."""
    if agent and not is_valid(agent):
        return (
            f"not recorded for shell commands: {agent!r} is not a usable agent name, "
            "so they keep any name declared before"
        )
    d = _dir(repo)
    keys = _harness(os.getppid())
    if d is None or not keys:
        return "not recorded for shell commands (needs a git repository and /proc)"
    try:
        # One lock for the whole read-modify-write: concurrent lanes share this directory,
        # so a holder check plus the write (or delete) it decides on must be one atomic
        # step, else a racing declare/withdraw slips between them (Bf80dab81b4). The block
        # is a few tiny file ops, so the lock is held for microseconds per call. The lock
        # file lives beside the records but is skipped by the sweep: it is the mutex, not a
        # record.
        lock = d / ".lock"
        with file_lock(lock):
            if d.is_dir():
                for old in d.iterdir():  # harnesses that have exited
                    if old.name != lock.name and _gone(old.name):
                        old.unlink(missing_ok=True)
            refused = []
            d.mkdir(exist_ok=True)
            for key in keys:
                if why := _record(d / key, key, agent, scope):
                    refused.append(why)
    except OSError as exc:
        return f"not recorded for shell commands: {exc}"
    if refused:
        return "not recorded for some shell commands: " + "; ".join(refused)
    return ""


def own(repo: Path | str, scope: str = "") -> str:
    """The record of THIS process's own harness (see `_harness`), or "": for a server
    restarting under it. Never an outer harness's: a nested agent CLI started from
    another agent's shell must not inherit that agent's name."""
    d = _dir(repo)
    if d is None or not d.is_dir():
        return ""
    for key in _harness(os.getppid()):
        try:
            name, tags = _read(d / key)
        except OSError:
            continue
        if _matches(name, tags, scope):
            return name
    return ""


def declared(repo: Path | str, scope: str = "") -> str:
    """The identity a harness above this process declared for `repo` and `scope` (its
    session's fingerprint), or ""."""
    d = _dir(repo)
    if d is None or not d.is_dir():
        return ""
    pid = os.getppid()
    for _ in range(_MAX_DEPTH):
        st = _stat(pid) if pid > 1 else None
        if st is None:
            return ""
        _comm, ppid, start = st
        try:
            name, tags = _read(d / f"{pid}-{start}")
        except OSError:
            pid = ppid
            continue
        if _matches(name, tags, scope):
            return name
        pid = ppid
    return ""


def liveness(repo: Path | str, agent: str) -> tuple[bool | None, list[int]]:
    """Is the harness that declared ``agent`` still running? ``(True, pids)`` when any of
    its records names a live process, ``(False, pids)`` when it has records and every one
    names a process that has DEFINITELY exited (a reused pid does not count as alive), and
    ``(None, [])`` when nothing is recorded -- an agent that never declared an identity
    cannot be seen to die. Read-only: the watchdog's crash check, never a signal."""
    d = _dir(repo)
    if d is None or not d.is_dir() or not agent:
        return None, []
    pids: list[int] = []
    gone = []
    try:
        entries = list(d.iterdir())
    except OSError:
        return None, []
    for f in entries:
        try:
            name, _tags = _read(f)
        except OSError:
            continue
        if name != agent:
            continue
        pids.append(int(f.name.partition("-")[0]) if f.name.partition("-")[0].isdigit() else 0)
        gone.append(_gone(f.name))
    if not gone:
        return None, []
    return (not all(gone)), pids
