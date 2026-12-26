"""Unreviewed ddflow code reads the real project and writes nothing in it (bug B273df54c32).

Code in a linked worktree of ddflow is a branch nobody has reviewed. Every worktree resolves to
the primary checkout's `.ddflow`, so running that code wrote to, and on 2026-12-24 deleted from,
the real project. `install` runs when the package is imported, so the CLI, the MCP server, a
detached job and a test are all covered; it does nothing for code that is not in such a worktree.

What it stops, through Python's audit events: opening for writing, removing, renaming, linking,
making a directory, changing a mode or a time, opening a database that is not read-only, and
starting a git command that is not known to only read. The refusal is an `OSError` like a
read-only disk's: whatever keeps a cache for a read goes on without it, and a command that has to
write ends with the refusal, which names the same command for the installed ddflow.

The one allowance (operator, Q6def0fabc0): the lane's own folder below `.ddflow/local/tmp`, and
temporary detached git worktrees inside it, which the lane's `ci` needs. It is fixed here: no
setting and no environment variable widens it or switches the guard off.

What it cannot see: what another program does, code in C, and a file opened before the import. git
it judges by its command line, by the variables that name its files and by its repository's own
settings; a copy of git under another name is another program. It guards against accidents, not
against code that means to get around it: only the system can do that (bug Ba05711e2d5).

It runs before everything else, so it imports nothing of ddflow until a decision needs it.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shlex
import sys
from _thread import get_ident
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .unreviewed_git import GitJudge, _pointer, _resolved, _there

_WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
#: audit event -> (index of a path, index of the directory fd it is relative to) of each path.
_CHANGES: dict[str, tuple[tuple[int, int | None], ...]] = {
    "os.remove": ((0, 1),),
    "os.rmdir": ((0, 1),),
    "os.mkdir": ((0, 2),),
    "os.truncate": ((0, None),),
    "os.utime": ((0, 3),),
    "os.chmod": ((0, 2),),
    "os.chown": ((0, 3),),
    "os.setxattr": ((0, None),),
    "os.removexattr": ((0, None),),
    "os.rename": ((0, 2), (1, 3)),
    # The source too: a second name inside the lane's folder would be a way to shared data.
    "os.link": ((0, 2), (1, 3)),
    "os.symlink": ((1, 2),),
}
#: Those that act on what a final symlink points to, not on the link.
_FOLLOWS = ("os.truncate", "os.utime", "os.chmod", "os.chown", "os.setxattr", "os.removexattr")


class UnreviewedWrite(PermissionError):
    """Unreviewed code tried to write to the real project. The errno is a read-only disk's, so a
    read that only wanted to keep a cache goes on without it."""

    exit_code = 3  # `core.outcome.REFUSED`, which cannot be imported this early

    def __init__(self, message: str) -> None:
        super().__init__(errno.EROFS, message)
        self.message = message

    def __str__(self) -> str:
        return self.message


def _database_refusal(message: str) -> Exception:
    """The same refusal, as what a database that cannot be written says. The module is loaded:
    it is what raised the event; importing it here would load it in every process."""
    sqlite = sys.modules["sqlite3"]
    refusal = type("UnreviewedDatabase", (sqlite.OperationalError,), {"exit_code": 3})(message)
    refusal.sqlite_errorcode = sqlite.SQLITE_READONLY
    refusal.sqlite_errorname = "SQLITE_READONLY"
    return refusal


def _decoded(text: str) -> str:
    """``text`` with "%41" and the like replaced by the byte they stand for."""
    raw = re.sub(rb"%([0-9a-fA-F]{2})", lambda m: bytes([int(m[1], 16)]), os.fsencode(text))
    return os.fsdecode(raw)


def database_file(name: Any) -> tuple[str, bool]:
    """(the file `sqlite3.connect` opens for ``name``, "" for none; whether it is opened to read
    only). A `file:` name is read as sqlite reads it: no host, "%41" decoded."""
    if isinstance(name, int):
        return "", True
    text = os.fsdecode(name)
    if text in ("", ":memory:"):
        return "", True
    if not text.startswith("file:"):
        return text, False
    path, _, query = text[len("file:") :].partition("#")[0].partition("?")
    if path.startswith("//"):
        path = "/" + path[2:].partition("/")[2]
    path = _decoded(path)
    options = [tuple(map(_decoded, o.partition("=")[::2])) for o in query.split("&")]
    # Of a repeated option sqlite takes the last `mode` and the first `immutable`.
    mode = next((value for key, value in reversed(options) if key == "mode"), "")
    fixed = next((value for key, value in options if key == "immutable"), "")
    if mode == "memory" or path == ":memory:":
        return "", True
    return path, mode == "ro" or fixed == "1"


def _opened(fd: int) -> Path:
    """The path of the open file ``fd``. Where the system does not tell (it has no /proc), the
    root: it belongs to no project, so only a path that names the project itself is refused."""
    try:
        return Path(f"/proc/self/fd/{fd}").readlink()
    except OSError:
        return Path("/")


def _here() -> Path:
    """The working directory; "/" when it was removed, where nothing of a project is."""
    try:
        return Path.cwd()
    except OSError:
        return Path("/")


#: `services.tmproot.LANE_NAME_MAX`.
_NAME_MAX = 48


def folder_name(lane: str) -> str:
    """`services.tmproot.lane_name`, which cannot be imported from here (a test holds them equal)."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", lane.strip()).strip(".-") or "lane"
    if len(name) <= _NAME_MAX:
        return name
    from .digest import content_digest

    return f"{name[: _NAME_MAX - 9]}-{content_digest(lane, length=8)}"


class Guard:
    """The decision for code in ``tree`` whose primary checkout is ``primary``."""

    def __init__(self, tree: Path, primary: Path) -> None:
        self.tree = tree.resolve()
        self.primary = primary.resolve()
        self.git = self.primary / ".git"
        self.judge = GitJudge(self)
        self.temps = self.primary / ".ddflow" / "local" / "tmp"
        self._lane: Path | None = None

    # -- where the lane may write -------------------------------------------------------------

    def _holder(self) -> str:
        """The lane that holds this worktree, from the record the installed ddflow keeps."""
        record = self.primary / ".ddflow" / "local" / "lease-snapshot.json"
        try:
            leases = json.loads(record.read_text(encoding="utf-8"))["data"]["leases"].values()
            for lease in leases:
                place = str(lease.get("worktree") or "")
                if place and (self.primary / place).resolve() == self.tree:
                    return str(lease["holder"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return ""

    def lane_folder(self) -> Path | None:
        """The lane's own temporary folder; None when the lane cannot be told. A tree that lies in
        such a folder (the checkout `ci` tests) belongs to that lane; any other to the lane holding
        its lease. Never from the environment. A folder that is itself a symlink is none."""
        if self._lane is None:
            if self.tree != self.temps and self.tree.is_relative_to(self.temps):
                name = self.tree.relative_to(self.temps).parts[0]
            elif holder := self._holder():
                name = folder_name(holder)
            else:
                return None  # not remembered: the lease may be recorded a moment later
            folder = self.temps / name
            if name == "cache" or folder.resolve() != folder:
                return None
            self._lane = folder
        return self._lane

    def in_lane(self, real: Path) -> bool:
        lane = self.lane_folder()
        return lane is not None and real != lane and real.is_relative_to(lane)

    def allows(self, real: Path) -> bool:
        """Whether unreviewed code may change ``real``, a path with every symlink resolved."""
        if not real.is_relative_to(self.primary) or real.is_relative_to(self.tree):
            return True
        return real.is_relative_to(self.temps) and self.in_lane(real)

    @staticmethod
    def resolve(path: Any, fd: Any = None, *, follow: bool = True) -> Path:
        """``path`` with symlinks and ".." resolved; the last part stays as it is when the
        operation acts on a link and not on its target."""
        if isinstance(path, int):
            return _opened(path)  # a file opened to read can still get another mode or time
        text = os.fsdecode(path)
        named = Path(text)
        if isinstance(fd, int) and fd >= 0 and not named.is_absolute():
            named = _opened(fd) / named
        named = _here() / named
        if follow or text.rstrip("/").endswith("..") or not named.name:
            return _resolved(named)
        return _resolved(named.parent) / named.name

    # -- the events ---------------------------------------------------------------------------

    def refuse(self, what: str) -> UnreviewedWrite:
        return UnreviewedWrite(
            f"this ddflow is unreviewed code ({self.tree}) and may not write to the real project: "
            f"{what}. Nothing was written. {self.instead()}"
        )

    def instead(self) -> str:
        """The same command for the installed ddflow."""
        python = self.primary / ".venv" / "bin" / "python3"
        if not python.exists():
            mine = Path(sys.executable).is_relative_to(self.tree)
            python = Path("python3" if mine else sys.executable)
        run = f"PYTHONPATH={shlex.quote(str(self.primary))} {shlex.quote(str(python))} -P -m ddflow"
        if sys.argv and Path(sys.argv[0]).name in ("ddflow", "__main__.py", "ddflow-script.py"):
            return (
                f"Run the same command with the installed ddflow: {run} {shlex.join(sys.argv[1:])}"
            )
        return f"Use the installed ddflow instead: {run} <command>"

    def check_change(self, event: str, args: tuple) -> None:
        for at, fd_at in _CHANGES[event]:
            fd = args[fd_at] if fd_at is not None and len(args) > fd_at else None
            reals = [self.resolve(args[at], fd, follow=False)]
            if event in _FOLLOWS or (event == "os.link" and at == 0):
                # On a link these act on it or on its target, and the event does not say which.
                reals.append(self.resolve(args[at], fd))
            for real in reals:
                if not self.allows(real) and not self._own_folder(event, real):
                    raise self._answer(event, real)

    def _own_folder(self, event: str, real: Path) -> bool:
        """The lane's folder itself may be made, never removed."""
        return event in ("os.mkdir", "os.chmod") and real == self.lane_folder()

    def _answer(self, event: str, real: Path) -> OSError:
        """The refusal; or what the system says to one who makes what is there or removes what is
        not, which callers wait for. Said here, not left to the system: by then the installed
        ddflow may have made or removed it."""
        if event == "os.mkdir" and _there(real):
            return FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(real))
        if event in ("os.remove", "os.rmdir") and not _there(real):
            return FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(real))
        return self.refuse(f"{event.partition('.')[2]} {real}")

    def check_open(self, path: Any, flags: Any) -> None:
        if isinstance(path, int) or not isinstance(flags, int) or not flags & _WRITES:
            return
        if get_ident() in _ASKED_ALREADY:
            return  # `_open_checked` knows the directory this path is relative to
        real = self.resolve(path)
        # A folder is opened to write only for a nameless file in it (`tempfile.TemporaryFile`).
        if not self.allows(real) and real != self.lane_folder():
            raise self.refuse(f"open {real} for writing")

    def check_database(self, name: Any) -> None:
        path, only_reads = database_file(name)
        if path and not only_reads and not self.allows(self.resolve(path)):
            raise _database_refusal(str(self.refuse(f"open the database {path}")))

    def check_process(self, program: Any, argv: Any, cwd: Any, env: Any) -> None:
        if isinstance(argv, (str, bytes, os.PathLike)):
            return
        words = [os.fsdecode(w) for w in argv]
        # What runs is the program; the first word is only what it is told its name is.
        run = os.fsdecode(program or words[0]) if words else ""
        place = self.resolve(cwd) if cwd else _here()
        # A path may be a link to git; a bare name is looked up, and is what it says.
        target = _resolved(place / run).stem if Path(run).name != run else ""
        if "git" in (Path(run).stem, target):
            if self.judge.check(words[1:], place, _given(env)):
                _leave_the_index(env)

    def __call__(self, event: str, args: tuple) -> None:
        if event == "open":
            self.check_open(args[0], args[2])
        elif event in _CHANGES:
            self.check_change(event, args)
        elif event == "sqlite3.connect":
            self.check_database(args[0])
        elif event == "subprocess.Popen":
            self.check_process(*args[:4])


def _given(env: Any) -> dict[str, str]:
    """The environment a child gets, as text: ``env``, or this process's own for None."""
    if env is None:
        return dict(_env().snapshot())
    return {os.fsdecode(k): os.fsdecode(v) for k, v in env.items()}


def _env() -> Any:
    from .env import DEFAULT

    return DEFAULT


#: The guard of this process: none for code that is not in a linked worktree of ddflow.
_ACTIVE: list[Guard] = []


def _find(tree: Path) -> Guard | None:
    if not (tree / ".git").is_file():
        return None  # an installed package, or a checkout of its own
    found = _pointer(tree)
    if found is None or found[1].name != ".git" or found[0] == found[1]:
        return None
    primary = found[1].parent
    if primary == tree or not (primary / "ddflow" / "__init__.py").is_file():
        return None
    return Guard(tree, primary)


def install(add: Callable[[Callable[[str, tuple]], None]] = sys.addaudithook) -> None:
    """Guard this process when its ddflow is a branch's. Once: an audit hook cannot be taken out."""
    if _ACTIVE:
        return
    guard = _find(Path(__file__).resolve().parents[2])
    if guard is not None:
        _ACTIVE.append(guard)
        os.open = _open_checked(os.open)
        add(guard)


def _leave_the_index(env: Any) -> None:
    """`git status` and `git diff` write what they learned about unchanged files back into the
    index. The one about to start with ``env`` (this process's own for None) does not: the last
    word on both settings is this one's."""
    get, put = (env.get, env.__setitem__) if env is not None else (_env().get, _env().set)
    as_key = os.fsencode if env and any(isinstance(k, bytes) for k in env) else str
    put(as_key("GIT_OPTIONAL_LOCKS"), as_key("0"))
    try:
        count = int(get(as_key("GIT_CONFIG_COUNT")) or 0)
    except ValueError:
        return  # git refuses to start with it
    last = os.fsdecode(get(as_key(f"GIT_CONFIG_KEY_{count - 1}")) or "")
    if (
        last != _AUTO_REFRESH
        or os.fsdecode(get(as_key(f"GIT_CONFIG_VALUE_{count - 1}"))) != "false"
    ):
        put(as_key(f"GIT_CONFIG_KEY_{count}"), as_key(_AUTO_REFRESH))
        put(as_key(f"GIT_CONFIG_VALUE_{count}"), as_key("false"))
        put(as_key("GIT_CONFIG_COUNT"), as_key(str(count + 1)))


_AUTO_REFRESH = "diff.autoRefreshIndex"


#: The threads inside an `os.open` that `_open_checked` has judged.
_ASKED_ALREADY: set[int] = set()


def _open_checked(system_open: Callable[..., int]) -> Callable[..., int]:
    """`os.open`, asking first when a path is relative to an open directory: its audit event says
    neither that there is one nor which."""

    def checked(path: Any, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if dir_fd is None or not flags & _WRITES:
            return system_open(path, flags, mode, dir_fd=dir_fd)
        check_at(dir_fd, path, follow=not flags & getattr(os, "O_NOFOLLOW", 0))
        _ASKED_ALREADY.add(get_ident())
        try:
            return system_open(path, flags, mode, dir_fd=dir_fd)
        finally:
            _ASKED_ALREADY.discard(get_ident())

    return checked


def active() -> Guard | None:
    return _ACTIVE[0] if _ACTIVE else None


def own_home(root: Path) -> Path:
    """Where a derived file of the project at ``root`` is kept: ``root``, but for unreviewed code
    its own worktree, which it may write. The file is made again there, never shared."""
    guard = active()
    return guard.tree if guard is not None and Path(root).resolve() == guard.primary else root


def check_at(fd: int, name: Any, *, follow: bool = False) -> None:
    """Refuse to write ``name`` in the open directory ``fd`` when unreviewed code may not. For what
    no audit event describes: `os.open` with ``dir_fd``, and a call into C."""
    guard = active()
    if guard is None:
        return
    real = guard.resolve(name, fd, follow=follow)
    if not guard.allows(real):
        raise guard.refuse(f"write {real}")
