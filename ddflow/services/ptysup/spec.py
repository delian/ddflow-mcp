"""What a pty supervisor is told to run, and the files it keeps (RS-pty-supervisor).

Everything lives in ``<work dir>/<lane>/pty/`` (0700, never /tmp): ``spec.json`` (what to run; 0600,
no secret VALUES: environment variables are named, and the supervisor reads their values from its
own environment), ``pty.sock`` (the private socket), ``state.json`` (what a reader needs when the
supervisor is gone: pid, child pid, owner and epoch, exit code, log head) and ``supervisor.log``
(the supervisor's own stderr, bounded by what it writes: lines about starts and failures only). Beside
``pty``, in ``<work dir>/<lane>/``: ``supervisor.lock``, which the one supervisor holds as long as it runs.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ...adapters import fsio
from ...adapters import proc as P

DIR = "pty"
SOCKET = "pty.sock"
SPEC = "spec.json"
#: In the lane's work directory, not in ``pty``: held by its supervisor as long as it runs, so that a
#: work directory has one, also after ``pty`` was deleted. Two would write its one io log, each its own
#: chain. When the whole directory was deleted, the new one has its own lock and its own log.
ALIVE = "supervisor.lock"
STATE = "state.json"
LOG = "supervisor.log"
LOCK = (
    "start.lock"  #: held while a launcher checks, cleans and starts: one start at a time per lane
)
#: Files read back are cut here: a state or spec file is a few hundred bytes, never megabytes.
_READ_MAX = 262_144


@dataclass
class Spec:
    """One lane's command and identity. ``env_names`` are copied from the supervisor's own
    environment into the child's; ``secret_names`` (a subset) are also redacted BY VALUE from the
    io log; ``fixed_env`` is literal and not secret."""

    lane: str
    repo: str
    argv: list[str]
    item: str = ""
    cwd: str = ""
    env_names: list[str] = field(default_factory=list)
    secret_names: list[str] = field(default_factory=list)
    fixed_env: dict[str, str] = field(default_factory=dict)
    owner: str = ""
    epoch: int = 0
    settings: dict[str, Any] = field(default_factory=dict)  #: `[pty_sup]` values in force at launch


def folder(work_dir: Path) -> Path:
    return work_dir / DIR


def socket_path(work_dir: Path) -> Path:
    return folder(work_dir) / SOCKET


def ensure_folder(work_dir: Path) -> Path | str:
    """The private ``pty`` folder (0700), or why it cannot be used (a symlink, no permission)."""
    d = folder(work_dir)
    if d.is_symlink():
        return f"{d} is a symlink: not followed"
    try:
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        d.chmod(0o700)
    except OSError as exc:
        return f"cannot create {d}: {exc.strerror or exc}"
    return d


def write_json(path: Path, obj: dict[str, Any]) -> None:
    """Atomically (0600) replace ``path`` with ``obj``."""
    fsio.atomic_write(
        path, json.dumps(obj, indent=1, sort_keys=True) + "\n", mode=0o600, fsync=False
    )


def read_json(path: Path) -> dict[str, Any] | None:
    """The JSON object in ``path`` (a bounded read, symlinks never followed), None when absent or bad."""
    try:
        if path.is_symlink():
            return None
        data = fsio.read_head_nofollow(path, _READ_MAX)
        got = json.loads(data.decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def write_spec(work_dir: Path, spec: Spec) -> Path:
    path = folder(work_dir) / SPEC
    write_json(path, asdict(spec))
    return path


def read_spec(path: Path) -> Spec | str:
    got = read_json(path)
    if got is None:
        return f"cannot read the spec {path}"
    try:
        argv = [str(a) for a in got["argv"]]
        if not argv:
            return "the spec has an empty argv"
        return Spec(
            lane=str(got["lane"]),
            repo=str(got["repo"]),
            argv=argv,
            item=str(got.get("item") or ""),
            cwd=str(got.get("cwd") or ""),
            env_names=[str(n) for n in got.get("env_names") or []],
            secret_names=[str(n) for n in got.get("secret_names") or []],
            fixed_env={str(k): str(v) for k, v in dict(got.get("fixed_env") or {}).items()},
            owner=str(got.get("owner") or ""),
            epoch=int(got.get("epoch") or 0),
            settings=dict(got.get("settings") or {}),
        )
    except (KeyError, TypeError, ValueError) as exc:
        return f"the spec {path} is not valid: {exc}"


def read_state(work_dir: Path) -> dict[str, Any] | None:
    return read_json(folder(work_dir) / STATE)


def pid_start(pid: int) -> str:
    """The kernel start time of ``pid`` (field 22 of /proc/<pid>/stat): with the pid it names one
    process life, so a recycled pid is not mistaken for the supervisor. "" when unknown."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        return text.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return ""


def supervisor_alive(state: dict[str, Any] | None) -> bool:
    """Whether the supervisor a state file names is still that process (pid and start time)."""
    if not state:
        return False
    pid = int(state.get("supervisor_pid") or 0)
    if pid <= 0:
        return False
    want = str(state.get("supervisor_start") or "")
    if not P.pid_exists(pid):
        return False
    # a state with no start time cannot vouch for a recycled pid (both are empty only where /proc is absent)
    return pid_start(pid) == want
