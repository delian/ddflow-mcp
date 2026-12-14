"""What a control session is, as the kernel can vouch for it (RS-owner-epoch).

A lane's owner is the control session that launched it (a harness process; harness subagents
share it). Whether that owner is still there must be DECIDABLE without waiting for a heartbeat
to go quiet: after a restart the answer is already in the kernel. An instance is the session id
plus the facts that tell one process life from another: the host, the boot id, the pid
namespace, the pid and the process start time (a reused pid has another start time).

Linux only (it reads /proc); elsewhere nothing is found and `current` says so with None.
Everything here is read-only and never raises.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..adapters import proc as P
from . import hostinfo
from .harness_identity import _stat

_BOOT_ID = "/proc/sys/kernel/random/boot_id"


@dataclass(frozen=True)
class Instance:
    """One life of one control-session process."""

    session: str
    boot_id: str
    pidns: str
    host: str
    pid: int
    start: str

    @property
    def key(self) -> str:
        return f"{self.host}:{self.boot_id}:{self.pidns}:{self.pid}:{self.start}"


class DeclaredParent(Instance):
    """The launching process observed for a declared coordinator."""


def boot_id() -> str:
    """The kernel's boot id ('' when unreadable): another value means the machine restarted."""
    try:
        return Path(_BOOT_ID).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def pid_namespace() -> str:
    """The pid namespace this process is in ('' when unreadable): pids of another one mean nothing."""
    try:
        return str(Path("/proc/self/ns/pid").readlink())
    except OSError:
        return ""


def hostname() -> str:
    return hostinfo.hostname()


def proc_start(pid: int) -> str:
    """The start time (clock ticks since boot, field 22 of /proc/<pid>/stat) of ``pid``, '' if it
    cannot be read: with the pid it identifies one process life."""
    try:
        got = _stat(int(pid)) if int(pid) > 0 else None
    except (TypeError, ValueError):
        return ""
    return got[2] if got else ""


def _zombie(pid: int) -> bool:
    """Whether ``pid`` has exited but is not yet reaped (state Z or X): not running."""
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_bytes().decode("utf-8", "replace")
        return raw[raw.rfind(")") + 1 :].split()[0] in ("Z", "X")
    except (OSError, ValueError, IndexError):
        return False


def _ppid(pid: int) -> int:
    got = _stat(pid)
    return got[1] if got else 0


def _here(session: str, pid: int, start: str, *, kind: type[Instance] = Instance) -> Instance:
    return kind(session, boot_id(), pid_namespace(), hostname(), pid, start)


def probe() -> Instance:
    """This very process, as the point other instances are judged from (`verdict`)."""
    pid = P.current_pid()
    return _here("", pid, proc_start(pid))


def declared_parent(session: str) -> Instance | None:
    """Bind a declaration to its observable parent, or to the declaring process without one.
    PID 0/1 may be a container launcher or a reaper: using this declaring process keeps the
    owner observable without inventing verified lineage or authorizing automatic adoption."""
    if not session:
        return None
    pid = P.parent_pid()
    has_parent = pid > 1
    pid = pid if has_parent else P.current_pid()
    start = proc_start(pid)
    if not start or (has_parent and P.parent_pid() != pid):
        return None
    return _here(session, pid, start, kind=DeclaredParent)


def _session_file(root: Path, pid: int) -> dict | None:
    try:
        data = json.loads((root / f"{pid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _matches(info: dict | None, start: str) -> bool:
    """A session file that names the live process (its start time matches): not a reused pid."""
    return bool(
        info and start and str(info.get("procStart", "")) == start and info.get("sessionId")
    )


def current(
    sessions_dirs: Sequence[str],
    pid_vars: Sequence[str],
    session_vars: Sequence[str],
    environ: Mapping[str, str],
) -> Instance | None:
    """The control session this process runs under, or None when there is none to name.

    First the nearest ancestor with a harness session file (``<dir>/<pid>.json`` with
    ``sessionId`` and ``procStart``, in any of ``sessions_dirs``) whose start time matches the
    live process; then the variables the harness exports (``pid_vars``, ``session_vars``),
    believed only when that pid is one of our ancestors or its session file confirms the
    session id and start time (an inherited variable outlives its process, and a re-used pid is
    somebody else). Never raises."""
    env = environ
    roots = [Path(d).expanduser() for d in sessions_dirs if d]
    ancestors: set[int] = set()
    pid = P.current_pid()
    for _ in range(64):  # a process tree is never deeper in practice
        if pid <= 1:
            break
        ancestors.add(pid)
        start = proc_start(pid)
        for root in roots:
            info = _session_file(root, pid)
            if _matches(info, start):
                return _here(str(info["sessionId"]), pid, start)
        pid = _ppid(pid)
    epid = _first_int(env, pid_vars)
    session = next((str(env[v]) for v in session_vars if env.get(v)), "")
    start = proc_start(epid) if epid > 1 else ""
    if not (session and start):
        return None
    confirmed = False
    for root in roots:
        info = _session_file(root, epid)
        confirmed = confirmed or (_matches(info, start) and info.get("sessionId") == session)
    return _here(session, epid, start) if epid in ancestors or confirmed else None


def _first_int(env: Mapping[str, str], names: Sequence[str]) -> int:
    for name in names:
        try:
            if env.get(name):
                return int(env[name])
        except ValueError:
            continue
    return 0


def verdict(rec: Instance, here: Instance | None) -> tuple[str, str]:
    """('alive' | 'dead' | 'unknown', why) for the process ``rec`` names, seen from ``here``.

    Decidable only on the same host and pid namespace (a boot id of another namespace is not
    comparable): another boot id means the machine restarted (dead); otherwise the pid and start time answer (a missing or re-used pid is dead). Another
    host, another pid namespace or an unreadable /proc is unknown, never guessed."""
    if here is None or not here.host or rec.host != here.host:
        return "unknown", "recorded on another host or from somewhere it cannot be checked"
    if rec.pidns != here.pidns or not here.pidns:
        return "unknown", "recorded in another pid namespace (a container), pids are not comparable"
    if rec.boot_id and here.boot_id and rec.boot_id != here.boot_id:
        return "dead", "the machine rebooted since (boot id changed)"
    if not Path("/proc/self").exists():
        return "unknown", "no /proc to check the process in"
    now = proc_start(rec.pid)
    if not now and rec.pid > 0 and P.pid_exists(rec.pid):
        # Refused (hidepid, another user's process) is not gone: no proof of death.
        return "unknown", f"process {rec.pid} exists but cannot be read"
    if not now or _zombie(rec.pid):
        return "dead", f"process {rec.pid} has exited"
    if rec.start and now != rec.start:
        return "dead", f"pid {rec.pid} is another process now (start time changed)"
    return "alive", f"process {rec.pid} is running"
