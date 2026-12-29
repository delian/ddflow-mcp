"""The `Proc` port and its default adapter: run subprocesses with stdin detached from the MCP
stdio session.

ddflow runs as an **MCP server over stdio**: the JSON-RPC session IS this process's
stdin and stdout. `subprocess.run(...)` without an explicit `stdin=` hands the child
that same pipe, so any child that reads stdin — a shell gate, a reviewer CLI, an `npx`
that wants to prompt, a git command in an unexpected mode — consumes the bytes the
protocol needed, or closes the descriptor outright.

The failure is as quiet as it gets: the server exits **zero**, with an empty stderr,
and the client sees a closed stream with nothing to explain it. It was found when a
companion-detection probe added to `ddflow setup` ended the MCP session on the very
next tool call.

So every subprocess in this package goes through here, and the default is
``stdin=DEVNULL``. A child that wants input must say so explicitly, which no caller
here does.

The long-lived server / stdio-relay helpers (`relay_stdio`, `run_piped`, `run_shell`,
the owner-watch) live in `ddflow.adapters.proc_server`, beside this module, and
`kill_group` / `stop_group` (signal and reap a session group) live here, so each file
stays under the r-small-files bound (ADP-migrate-homes). `ddflow.infra.proc` re-exports
both.
"""

from __future__ import annotations

import contextlib
import functools
import os
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, NoReturn, Protocol, runtime_checkable

from . import resources as R
from .ports import port

#: Signals a run owner may block while it reads their sender.
CAPTURED_SIGNALS = ("SIGTERM", "SIGHUP", "SIGINT")

#: Re-exported so callers need only import this module.
DEVNULL = subprocess.DEVNULL
PIPE = subprocess.PIPE
CalledProcessError = subprocess.CalledProcessError
SubprocessError = subprocess.SubprocessError
TimeoutExpired = subprocess.TimeoutExpired
Popen = subprocess.Popen
CompletedProcess = subprocess.CompletedProcess
#: `Popen` whose reap keeps its own rusage (see `resources.metered`).
MeteredPopen = R.metered(subprocess.Popen)


@port
@runtime_checkable
class Proc(Protocol):
    """Run subprocesses with stdin detached from the MCP stdio session.

    Home: `ddflow.adapters.proc` (compat re-export `ddflow.infra.proc`). Single adapter; a
    second process runner is a bug.
    """

    def run(self, *args: Any, **kwargs: Any) -> Any:
        """`subprocess.run` with `stdin=DEVNULL` by default; the stdlib result."""

    def capture(self, argv: list[str], *, timeout: float | None, **kwargs: Any) -> Any:
        """Run `argv` captured as text, never raising for the command's own trouble; the
        `Captured` value's `error` carries it."""

    def spawn_shell(self, line: str, **kwargs: Any) -> Any:
        """One shell line; a `ShellResult` whose `ok`/`finished` never read a missing
        binary as a failed command."""


def run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
    """`subprocess.run` with stdin detached unless the caller insists otherwise.

    ``input=`` is left alone: it already gives the child its own pipe, and setting both
    is a ValueError. That combination is the legitimate case — a reviewer CLI fed a
    diff on stdin — and it is safe precisely because the child is not holding ours.

    The test keys off the **value**, not the key. `"input" not in kwargs` left a hole
    at `proc.run(cmd, input=None)`: the guard declined to set `stdin`, and
    `subprocess.run`'s own `if input is not None` also declined, so the child inherited
    fd 0 — the JSON-RPC stream — through the shim written to make that impossible.
    `input=None` is the natural shape of "no diff to send", so the hole sits exactly
    where a caller would fall into it.
    """
    if kwargs.get("input") is None:
        kwargs.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.run(*args, **inherit_unblocked(kwargs))


def replace_process(path: str, argv: list[str], env: dict[str, str]) -> None:
    """Replace this process with ``path`` (same pid, same stdio), `os.execve`. Returns only by
    raising `OSError`: the one `exec` in the package, here so the stdin-guard ratchet has one
    place to look. Flush what the caller owns first; nothing runs after this succeeds."""
    os.execve(path, argv, env)


def current_pid() -> int:
    """This process's id (`os.getpid`)."""
    return os.getpid()


def _process_stat_parts(pid: int, procfs: Path = Path("/proc")) -> tuple[str, list[str]] | None:
    """A process name and the fields after it, or None when `/proc` cannot supply them."""
    try:
        raw = (procfs / str(pid) / "stat").read_bytes().decode("utf-8", "replace")
    except OSError:
        return None
    # The name may itself contain spaces or closing parentheses.
    comm, _, rest = raw[raw.find("(") + 1 :].rpartition(")")
    return comm, rest.split()


def process_stat(pid: int, procfs: Path = Path("/proc")) -> tuple[str, int, str] | None:
    """Linux process name, parent PID and start clock ticks, or None if unavailable."""
    parts = _process_stat_parts(pid, procfs)
    if parts is None:
        return None
    comm, fields = parts
    try:
        return comm, int(fields[1]), fields[19]
    except (IndexError, ValueError):
        return None


def marked_ancestor(
    pid: int, names: tuple[str, ...], *, top: int = 0, procfs: Path = Path("/proc")
) -> tuple[int, str] | None:
    """The nearest process from ``pid`` upwards whose start environment sets one of ``names``, as
    ``(pid, name)``; None when none does. ``top`` ends the walk before it. A process of another user
    cannot be read and is walked past; without a procfs there is nothing to walk."""
    seen: set[int] = set()  # no depth limit: giving up would read as "a person"
    while pid not in seen:
        seen.add(pid)
        st = process_stat(pid, procfs) if pid > 0 and pid != top else None
        if st is None:
            break
        try:
            env = (procfs / str(pid) / "environ").read_bytes().split(b"\0")
        except OSError:
            env = []
        for name in names:
            prefix = name.encode() + b"="
            if any(v.startswith(prefix) and len(v) > len(prefix) for v in env):
                return pid, name
        pid = st[1]
    return None


def _descendants(pid: int, procfs: Path) -> list[tuple[int, str]] | None:
    """(pid, name) of every process under ``pid``, parents first; None without a readable procfs."""
    try:
        ids = sorted(int(d.name) for d in procfs.iterdir() if d.name.isdigit())
    except OSError:
        return None
    children: dict[int, list[tuple[int, str]]] = {}
    for child in ids:
        if st := process_stat(child, procfs):
            children.setdefault(st[1], []).append((child, st[0]))
    found: list[tuple[int, str]] = []
    todo, seen = [int(pid)], {int(pid)}
    while todo:
        for child, name in children.get(todo.pop(0), []):
            if child not in seen:
                seen.add(child)
                todo.append(child)
                found.append((child, name))
    return found


def descendant_names(pid: int, *, limit: int, procfs: Path = Path("/proc")) -> list[str] | None:
    """The process names under ``pid`` at any depth, parents first, at most ``limit`` and then how
    many more; None without a readable procfs. Names only: a command line can hold a secret."""
    found = _descendants(pid, procfs)
    if found is None:
        return None
    names = [name for _, name in found]
    more = len(names) - limit
    return names[:limit] + ([f"+{more} more"] if more > 0 else [])


def tree_states(pid: int, *, limit: int, procfs: Path = Path("/proc")) -> list[str] | None:
    """One line per process of the tree rooted at ``pid`` (itself first, at most ``limit``): pid,
    parent, name, state and the kernel function it waits in (`wchan`). Never a command line."""
    found = _descendants(pid, procfs)
    if found is None:
        return None
    out = []
    for p in [int(pid), *(c for c, _ in found)][:limit]:
        parts = _process_stat_parts(p, procfs)
        if parts is None or not parts[1][1:]:  # state and parent
            continue
        try:
            wchan = (
                (procfs / str(p) / "wchan").read_text(encoding="utf-8", errors="replace").strip()
            )
        except OSError:
            wchan = "unreadable"
        name, fields = parts
        out.append(f"pid {p} ppid {fields[1]} {name} state {fields[0]} wchan {wchan or '0'}")
    return out


#: /proc/net/tcp: the state code of an established connection, and how an IPv4 address is written
#: in the IPv6 table on a little- and a big-endian host (the two ends of one dual-stack connection
#: must compare equal).
_ESTABLISHED = "01"
_V4_IN_V6 = ("0000000000000000FFFF0000", "00000000000000000000FFFF")


def _plain(address: str) -> str:
    """``address:port`` with an IPv4-mapped IPv6 address written as the IPv4 one."""
    for prefix in _V4_IN_V6:
        address = address.removeprefix(prefix)
    return address


def _one_network(pids: list[int], procfs: Path) -> bool:
    """Every live process of ``pids`` is in the first one's network namespace: only its tables are
    read. One that cannot be told is not."""
    seen: set[str] = set()
    for p in pids:
        try:
            seen.add(str((procfs / str(p) / "ns" / "net").readlink()))
        except (FileNotFoundError, ProcessLookupError):
            continue  # gone
        except OSError:
            return False
    return len(seen) <= 1


def _socket_inodes(pid: int, procfs: Path) -> set[str] | None:
    """The socket inodes ``pid`` holds; empty for a process that is gone, None when unreadable."""
    out: set[str] = set()
    try:
        for fd in (procfs / str(pid) / "fd").iterdir():
            try:
                to = str(fd.readlink())
            except FileNotFoundError:
                continue  # closed while listed
            if to.startswith("socket:["):
                out.add(to[len("socket:[") : -1])
    except (FileNotFoundError, ProcessLookupError):
        return set()
    except OSError:
        return None
    return out


def tree_connections(pid: int, *, procfs: Path = Path("/proc")) -> list[int] | None:
    """The remote ports of the established TCP connections that LEAVE the process tree rooted at
    ``pid`` (a pair with both ends inside it is not one), sorted; None when that cannot be read
    (no procfs, another user's process, a process in another network namespace): unknown, never
    "none"."""
    found = _descendants(pid, procfs) if pid > 0 else None
    if found is None or process_stat(pid, procfs) is None:
        return None
    tree = [int(pid), *(c for c, _ in found)]
    if not _one_network(tree, procfs):
        return None
    mine: set[str] = set()
    for p in tree:
        got = _socket_inodes(p, procfs)
        if got is None:
            return None
        mine |= got
    ends: list[tuple[str, str]] = []
    for table in ("tcp", "tcp6"):
        try:
            rows = (procfs / str(pid) / "net" / table).read_text(encoding="ascii").splitlines()[1:]
        except FileNotFoundError:
            if table == "tcp6":
                continue  # a host without IPv6
            return None
        except OSError:
            return None
        for row in rows:
            match row.split():  # sl, local, remote, state, ... inode in the tenth column
                case [_, local, remote, state, _, _, _, _, _, inode, *_] if (
                    state == _ESTABLISHED and inode in mine
                ):
                    ends.append((_plain(local), _plain(remote)))
    local = {a for a, _ in ends}
    return sorted(int(b.rsplit(":", 1)[1], 16) for _, b in ends if b not in local)


def home_and_cwd(pid: int, timeout_s: float, *, procfs: Path = Path("/proc")) -> tuple[str, str]:
    """(``HOME`` in the environment ``pid`` was started with, its working directory), each ""
    when it cannot be read (another user's process, or the process is gone): where a process
    lives, for a caller that must know whose it is before anything signals it. Without a
    procfs (macOS, some containers) the environment is not readable and the working directory
    comes from `lsof`, which may take ``timeout_s`` (the caller's own budget)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return "", ""
    if pid <= 0:
        return "", ""
    if not procfs.is_dir():
        return "", _cwd_by_lsof(pid, timeout_s)
    home = cwd = ""
    try:
        for entry in (procfs / str(pid) / "environ").read_bytes().split(b"\0"):
            if entry.startswith(b"HOME="):
                home = os.fsdecode(entry[5:])
                break
    except OSError:
        pass
    try:
        cwd = str((procfs / str(pid) / "cwd").readlink())
    except OSError:
        pass
    return home, cwd


def _cwd_by_lsof(pid: int, timeout_s: float) -> str:
    """The working directory of ``pid`` from `lsof -a -d cwd -p <pid> -Fn` (its `n<path>` line);
    "" when lsof is absent, fails or names none."""
    got = capture(["lsof", "-a", "-d", "cwd", "-p", str(pid), "-Fn"], timeout=timeout_s)
    if not got.ran or got.returncode != 0:
        return ""
    return next((ln[1:] for ln in got.stdout.splitlines() if ln.startswith("n/")), "")


def alive(pid: int) -> bool:
    """Whether pid names a live process rather than a zombie or an absent process."""
    if pid <= 0:
        return False
    # Read first: kill(0) first leaves a window where an exited process reads as alive (R6bd8dc9e7b).
    parts = _process_stat_parts(pid)
    if parts is None or not parts[1]:
        return pid_exists(pid)  # no readable /proc: preserve the non-/proc liveness fallback
    return parts[1][0] != "Z"


def proc_start(pid: int) -> str:
    """The kernel's start identity for pid, or "" when it is unavailable."""
    parts = _process_stat_parts(pid)
    if parts is None:
        return ""
    try:
        return parts[1][19]
    except IndexError:
        return ""


def signal_pid(pid: int, sig: int, *, group: bool = False) -> bool:
    """Send ``sig`` to process ``pid`` (`os.kill`); with ``group`` to its whole process group
    first (`os.killpg`), falling back to the pid alone when the group cannot be reached. True
    when a signal was delivered, False when the process is gone or is not ours to signal."""
    if group:
        with contextlib.suppress(OSError):
            os.killpg(pid, sig)
            return True
    try:
        os.kill(pid, sig)
    except OSError:
        return False
    return True


def pid_exists(pid: int) -> bool:
    """Whether a process ``pid`` has an entry (`os.kill(pid, 0)`): one this user may not signal
    still exists (True); a pid that names no process, or is out of range, does not (False).
    A zombie keeps its entry: telling it apart is the caller's job. ``pid <= 0`` names a
    process group, not a process: the caller must rule it out first."""
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True
    return True


def duplicate_fd(fd: int) -> int:
    """A new descriptor for the open descriptor ``fd`` (`os.dup`); raises OSError."""
    return os.dup(fd)


def write_fd(fd: int, data: bytes) -> int:
    """Write ``data`` straight to descriptor ``fd``, unbuffered (`os.write`); raises OSError."""
    return os.write(fd, data)


def cpu_count() -> int:
    """The logical cores this host reports (`os.cpu_count`), 0 when it cannot say."""
    return os.cpu_count() or 0


def parent_pid() -> int:
    """The id of this process's parent (`os.getppid`): 1 or a subreaper's once it was orphaned."""
    return os.getppid()


def hard_exit(code: int) -> NoReturn:
    """End this process NOW with ``code``, skipping interpreter shutdown (`os._exit`)."""
    os._exit(code)


def wait_rusage(pid: int) -> tuple[int, Any]:
    """Block until child ``pid`` ends; ``(returncode, rusage)`` with a signal death as the
    negative signal number, as `subprocess` reports it (`os.wait4`). Raises OSError."""
    _, status, ru = os.wait4(pid, 0)
    if os.WIFSIGNALED(status):
        return -os.WTERMSIG(status), ru
    return os.WEXITSTATUS(status), ru


def inherit_unblocked(kwargs: dict[str, Any]) -> dict[str, Any]:
    """``kwargs`` for a spawn, plus a ``preexec_fn`` that clears, in the CHILD, the termination
    signals this thread holds blocked. The run owner blocks them to read their sender
    (`services.gates.kill_facts`) and a signal mask survives ``exec``: without this every
    command it starts could not be told to stop. Nothing is added where none of them is
    blocked here (the normal case: the plain vfork spawn stays), or where the caller passed
    its own ``preexec_fn``."""
    if kwargs.get("preexec_fn") is not None or not hasattr(signal, "pthread_sigmask"):
        return kwargs
    try:
        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    except (OSError, ValueError):
        return kwargs
    mine = sorted(
        {getattr(signal, n) for n in CAPTURED_SIGNALS if hasattr(signal, n)} & set(blocked)
    )
    if not mine:
        return kwargs
    return {
        **kwargs,
        "preexec_fn": functools.partial(signal.pthread_sigmask, signal.SIG_UNBLOCK, mine),
    }


def popen(*args: Any, cls: type = subprocess.Popen, **kwargs: Any) -> subprocess.Popen:
    """`subprocess.Popen` (or ``cls``, a subclass: `resources.MeteredPopen`) with the same default."""
    kwargs.setdefault("stdin", DEVNULL)
    return cls(*args, **inherit_unblocked(kwargs))


@dataclass
class Captured:
    """How an argv run ended, as a value: `capture`'s answer.

    ``returncode``/``stdout``/``stderr`` are what `subprocess.run` would hold (None and
    empty when the command did not finish); ``error`` is the exception that stopped it
    (a `TimeoutExpired` when ``timed_out``, else the OSError / SubprocessError that
    kept it from running), None when it ran to an exit status.
    """

    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    error: BaseException | None = None
    #: What the command cost (`resources.Resources`); None when it never started.
    resources: R.Resources | None = None

    @property
    def timed_out(self) -> bool:
        return isinstance(self.error, subprocess.TimeoutExpired)

    @property
    def ran(self) -> bool:
        return self.error is None

    def unwrap(self) -> Captured:
        """``self`` when it ran; else raise ``error`` as `run` would have."""
        if self.error is not None:
            raise self.error
        return self


def capture(
    argv: list[str],
    *,
    timeout: float | None,
    cwd: Any = None,
    env: dict[str, str] | None = None,
    input: str | None = None,
    encoding: str | None = None,
    errors: str | None = None,
) -> Captured:
    """Run ``argv`` to completion with its output captured as text, never raising for the
    command's own trouble: a timeout, a missing binary or an OSError comes back in
    ``error`` (`unwrap` raises it for a caller that lets it through). stdin is /dev/null
    unless ``input`` is given (see `run`)."""
    before = R.children_snapshot()
    try:
        done = run(
            argv,
            cwd=cwd,
            env=env,
            input=input,
            capture_output=True,
            text=True,
            encoding=encoding,
            errors=errors,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:  # it started and was killed: what it cost, as a delta
        return Captured(error=exc, resources=R.measure(None, before))
    except (subprocess.SubprocessError, OSError) as exc:
        return Captured(error=exc)
    # `run` is the seam the call sites patch, and `subprocess.run` hands back no Popen, so
    # there is no wait4 here: the RUSAGE_CHILDREN delta, marked approximate (`resources.DELTA`).
    return Captured(
        done.returncode,
        done.stdout or "",
        done.stderr or "",
        resources=R.measure(None, before),
    )


def _popen_shell(command: str, *, cls: type | None = None, **kwargs: Any) -> subprocess.Popen:
    """The one shell spawn: every operator shell line starts here, through `popen`."""
    return popen(
        command,
        cls=cls or subprocess.Popen,
        shell=True,  # nosec B602 B604 -- the operator's authorized shell line
        **kwargs,
    )


def spawn_shell(
    command: str,
    *,
    env: dict[str, str] | None = None,
    cwd: Any = None,
    stdin: Any = subprocess.DEVNULL,
    stdout: Any = subprocess.PIPE,
    stderr: Any = subprocess.PIPE,
) -> subprocess.Popen:
    """Start an operator's shell line without waiting: text mode, a session of its own (so
    `kill_group` reaches everything it started), stdin detached unless ``stdin`` says
    otherwise. The streaming counterpart of `run_shell`; may raise OSError/ValueError."""
    return _popen_shell(
        command,
        **inherit_unblocked(
            {
                "cwd": cwd,
                "env": env,
                "stdin": stdin,
                "stdout": stdout,
                "stderr": stderr,
                "text": True,
                "start_new_session": True,
            }
        ),
    )


def stop_group(p: subprocess.Popen, *, reap_s: float = 10) -> None:
    """Kill ``p`` and everything it started, then reap it (waiting at most ``reap_s``)."""
    kill_group(p)
    with contextlib.suppress(subprocess.TimeoutExpired):
        p.wait(timeout=reap_s)


def run_shell_in_group(command: str, drain: Callable[[BinaryIO], None]) -> int:
    """Run an authorized line inside its current group and drain its merged output."""
    with _popen_shell(
        command,
        stdin=DEVNULL,
        stdout=PIPE,
        stderr=subprocess.STDOUT,
    ) as child:
        assert child.stdout is not None
        drain(child.stdout)
        return child.wait()


def kill_group(p: subprocess.Popen, sig: int | None = None) -> None:
    """Signal ``p`` AND everything it started: its whole process group (``sig``; SIGKILL when None,
    SIGTERM to ask it to stop first). SIGKILL is named only on POSIX: Windows has no such signal.

    ``p`` must have been started in a session of its own (`run_shell` does), so the
    group is its pid; call it before ``p`` is reaped, while that pid -- and so the group
    id -- is still reserved and cannot name a recycled process. Windows has no process
    groups: `taskkill /T` ends the tree, and `kill` the shell if that could not run.
    """
    if os.name == "posix":
        try:
            os.killpg(p.pid, signal.SIGKILL if sig is None else sig)
            return
        except (ProcessLookupError, PermissionError):
            pass  # gone already, or not ours: the direct child is all we can still reach
    else:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            run(
                ["taskkill", "/F", "/T", "/PID", str(p.pid)],
                capture_output=True,
                timeout=TIMEOUTS["instant"],
            )
    with contextlib.suppress(OSError):
        if sig is None or sig == getattr(signal, "SIGKILL", None):
            p.kill()
        else:
            p.terminate()


#: Every named timeout in seconds, in one table (D-unify: one process layer). A call site
#: names the entry that describes it; the number is changed here, once.
TIMEOUTS: dict[str, int] = {
    #: a git command (`adapters.git.run`'s default); a merge, a worktree add
    "git": 300,
    #: a git path listing (`adapters.git.git_paths`)
    "git_listing": 60,
    #: a quick probe of the environment: `git config`, `rev-parse`, a version flag
    "probe": 30,
    #: a call that must answer at once: a process-table read, a taskkill
    "instant": 10,
    #: a command gate or a `[ci]` run that sets no timeout of its own
    "gate": 1800,
    #: a project's own test suite run for a baseline (onboarding)
    "suite_baseline": 900,
    #: the grace after a kill before giving up on draining a child's pipes
    "drain": 10,
}
