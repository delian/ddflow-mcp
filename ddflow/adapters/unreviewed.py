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

What it cannot see: a program that is not Python (other than how git is started), code in C, a
file opened before the import, and `os.open` with ``dir_fd``, whose event does not say so: the
two modules of ddflow that use it call `check_at`. It guards against accidents, not intent.

It runs before everything else, so it imports nothing of ddflow until a decision needs it.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shlex
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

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

#: git commands that only read, whatever their arguments.
_GIT_READS = frozenset(
    "annotate archive blame cat-file check-attr check-ignore check-mailmap check-ref-format cherry "
    "count-objects describe diff diff-files diff-index diff-tree fmt-merge-msg for-each-ref "
    "for-each-repo grep help interpret-trailers log ls-files ls-remote ls-tree merge-base name-rev patch-id range-diff rev-list "
    "rev-parse shortlog show show-branch show-ref status var version whatchanged".split()
)
#: Options that make one of them write a file.
_GIT_TO_FILE = frozenset({"--output", "-o", "--in-place"})
#: git commands that only read when they are asked in one of these ways (a first word, or an
#: option), or, for "", when they are given nothing but options.
_GIT_ASKS: dict[str, tuple[str, ...]] = {
    "branch": ("--list", "-l", "--show-current", "--contains", "--merged", "--no-merged", ""),
    "config": (
        "--get",
        "--get-all",
        "--get-regexp",
        "--get-urlmatch",
        "--list",
        "-l",
        "get",
        "list",
    ),
    "notes": ("list", "show"),
    "reflog": ("show", "exists", ""),
    "remote": ("get-url", "show", ""),
    "stash": ("list", "show"),
    "submodule": ("status", ""),
    "symbolic-ref": ("--short",),
    "tag": ("--list", "-l", "--points-at", "--contains", "--merged", "--no-merged", ""),
    "worktree": ("list",),
}
#: Options that make a command of `_GIT_ASKS` write although it also asks.
_GIT_CHANGES = frozenset(
    "-d -D --delete -m -M --move -c -C --copy -f --force -u --set-upstream-to --unset-upstream "
    "--edit-description -a --annotate -s --sign --unset --unset-all --add --replace-all "
    "--rename-section --remove-section --edit -e".split()
)
#: What git may do inside a temporary detached worktree of the lane: it moves that worktree's
#: own HEAD, index and files, and no name (branch, tag, stash) the other checkouts share.
_GIT_IN_SCRATCH = frozenset(
    "add apply clean commit merge read-tree reset rm update-index write-tree".split()
)
#: git's own options that take the next word as their value.
_GIT_VALUED = frozenset("-C -c --git-dir --work-tree --namespace --exec-path --config-env".split())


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


def _resolved(path: Path) -> Path:
    """``path`` with symlinks and ".." resolved. A loop of links has no target: the system refuses
    whatever is done through it, so the path itself is judged."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def _here() -> Path:
    """The working directory; "/" when it was removed, where nothing of a project is."""
    try:
        return Path.cwd()
    except OSError:
        return Path("/")


def _there(path: Path) -> bool:
    """Whether anything is at ``path``, a dangling link included."""
    return path.is_symlink() or path.exists()


def _pointer(tree: Path) -> tuple[Path, Path] | None:
    """(git directory, common directory) of the checkout at ``tree``, from the files git keeps."""
    entry = tree / ".git"
    if entry.is_dir():
        return entry.resolve(), entry.resolve()
    try:
        line = entry.read_text(encoding="utf-8", errors="surrogateescape").strip()
        if not line.startswith("gitdir:"):
            return None
        gitdir = (tree / line[len("gitdir:") :].strip()).resolve()
        common = (gitdir / "commondir").read_text(encoding="utf-8", errors="surrogateescape")
        return gitdir, (gitdir / common.strip()).resolve()
    except (OSError, ValueError):
        return None


def _checkout(place: Path) -> tuple[Path, Path] | None:
    """`_pointer` of the checkout that a git command standing in ``place`` works on."""
    here = _resolved(place)
    for folder in (here, *here.parents):
        if _there(folder / ".git"):
            return _pointer(folder)
    return None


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

    def _in_lane(self, real: Path) -> bool:
        lane = self.lane_folder()
        return lane is not None and real != lane and real.is_relative_to(lane)

    def allows(self, real: Path) -> bool:
        """Whether unreviewed code may change ``real``, a path with every symlink resolved."""
        if not real.is_relative_to(self.primary) or real.is_relative_to(self.tree):
            return True
        return real.is_relative_to(self.temps) and self._in_lane(real)

    @staticmethod
    def resolve(path: Any, fd: Any = None, *, follow: bool = True) -> Path:
        """``path`` with symlinks and ".." resolved; the last part stays as it is when the
        operation acts on a link and not on its target."""
        text = os.fsdecode(path)
        named = Path(text)
        if isinstance(fd, int) and fd >= 0 and not named.is_absolute():
            named = Path(f"/proc/self/fd/{fd}").readlink() / named
        named = _here() / named
        if follow or text.rstrip("/").endswith("..") or not named.name:
            return _resolved(named)
        return _resolved(named.parent) / named.name

    # -- the events ---------------------------------------------------------------------------

    def _refuse(self, what: str) -> UnreviewedWrite:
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
            path = args[at]
            if isinstance(path, int):
                continue  # an open file: it was checked when it was opened
            fd = args[fd_at] if fd_at is not None and len(args) > fd_at else None
            real = self.resolve(path, fd, follow=event in _FOLLOWS)
            if not self.allows(real) and not self._harmless(event, real):
                raise self._refuse(f"{event.partition('.')[2]} {real}")

    def _harmless(self, event: str, real: Path) -> bool:
        """The lane's folder itself may be made, never removed. And the system refuses by itself,
        with the answer callers wait for, to make what is there and to remove what is not."""
        if event in ("os.mkdir", "os.chmod") and real == self.lane_folder():
            return True
        if event == "os.mkdir":
            return _there(real)
        return event in ("os.remove", "os.rmdir") and not _there(real)

    def check_open(self, path: Any, flags: Any) -> None:
        if isinstance(path, int) or not isinstance(flags, int) or not flags & _WRITES:
            return
        real = self.resolve(path)
        if not self.allows(real):
            raise self._refuse(f"open {real} for writing")

    def check_database(self, name: Any) -> None:
        if isinstance(name, int):
            return
        text = os.fsdecode(name)
        if text in ("", ":memory:"):
            return
        if text.startswith("file:"):
            text, _, options = text[len("file:") :].partition("?")
            if {"mode=ro", "immutable=1", "mode=memory"} & set(options.split("&")):
                return
        if not self.allows(self.resolve(text)):
            raise _database_refusal(str(self._refuse(f"open the database {text}")))

    def check_process(self, argv: Any, cwd: Any, env: Any) -> None:
        if isinstance(argv, (str, bytes, os.PathLike)):
            return
        words = [os.fsdecode(w) for w in argv]
        if words and Path(words[0]).stem == "git":
            self.check_git(words[1:], self.resolve(cwd) if cwd else _here(), env)

    def check_git(self, words: list[str], place: Path, env: Any) -> None:
        options, verb, rest = _git_words(words)
        for name, value in options:
            if name == "-C":
                place = place / value
        if verb in ("init", "clone"):
            place = place / _made_at(verb, rest)  # what it makes, not where it is called from
            if self.allows(_resolved(place)) and not _there(place / ".git"):
                return  # a new repository of its own
        named = next((v for n, v in options if n == "--git-dir"), "") or _git_dir(env)
        if self._works_on_ours(place, named) and not self.git_allowed(
            place, verb, rest, elsewhere=bool(named)
        ):
            raise self._refuse(f"git {verb} in {_resolved(place)}")

    def _works_on_ours(self, place: Path, named: str) -> bool:
        """Whether a git command standing in ``place`` works on the real project's repository."""
        if named:
            return _resolved(place / named).is_relative_to(self.git)
        found = _checkout(place)
        return found is not None and found[1] == self.git

    def git_allowed(self, place: Path, verb: str, rest: list[str], *, elsewhere: bool) -> bool:
        if not verb or _git_reads(verb, rest):
            return True
        if verb == "worktree":
            return self._scratch_worktree(place, rest)
        if elsewhere or not self._in_lane(_resolved(place)) or not _detached(place):
            return False
        if verb == "checkout":
            names = {"-b", "-B", "--orphan", "-t", "--track"} & {w.partition("=")[0] for w in rest}
            return not names and ("--detach" in rest or "--" in rest)
        return verb in _GIT_IN_SCRATCH

    def _scratch_worktree(self, place: Path, rest: list[str]) -> bool:
        """`worktree add --detach` and `worktree remove` of a tree in the lane's folder. Not
        `prune`: it drops the registration of every worktree whose folder is missing, not only
        the lane's; the installed ddflow prunes."""
        named = [w for w in rest[1:] if not w.startswith("-")]
        if not named or rest[0] not in ("add", "remove"):
            return False
        if rest[0] == "add" and ("--detach" not in rest or {"-b", "-B", "--orphan"} & set(rest)):
            return False
        return self._in_lane(_resolved(place / named[0]))

    def __call__(self, event: str, args: tuple) -> None:
        if event == "open":
            self.check_open(args[0], args[2])
        elif event in _CHANGES:
            self.check_change(event, args)
        elif event == "sqlite3.connect":
            self.check_database(args[0])
        elif event == "subprocess.Popen":
            self.check_process(args[1], args[2], args[3])


def _git_dir(env: Any) -> str:
    """The repository a child's environment sends git to ("" for none)."""
    if env is None:
        from .env import DEFAULT as ENV

        return ENV.get("GIT_DIR") or ""
    return next((os.fsdecode(v) for k, v in env.items() if os.fsdecode(k) == "GIT_DIR"), "")


def _git_words(words: list[str]) -> tuple[list[tuple[str, str]], str, list[str]]:
    """(git's own options with their values, the command, its arguments)."""
    options: list[tuple[str, str]] = []
    left: Iterator[str] = iter(words)
    for word in left:
        if word in _GIT_VALUED:
            options.append((word, next(left, "")))
        elif word.startswith("-"):
            name, _, value = word.partition("=")
            options.append((name, value))
        else:
            return options, word, list(left)
    return options, "", []


def _made_at(verb: str, rest: list[str]) -> str:
    """The folder `git init` or `git clone` makes its repository in, as the command names it."""
    valued = ("-b", "--initial-branch", "--branch", "--template", "--separate-git-dir", "-o")
    valued += ("--origin", "--depth", "--reference", "-c", "--config", "-j", "--jobs")
    named, left = [], iter(rest)
    for word in left:
        if word in valued:
            next(left, "")
        elif not word.startswith("-"):
            named.append(word)
    if verb == "init":
        return named[0] if named else "."
    source = named[0].rstrip("/") if named else "."
    return named[1] if len(named) > 1 else Path(source).name.removesuffix(".git")


def _git_reads(verb: str, rest: list[str]) -> bool:
    if verb in _GIT_READS:
        return not _GIT_TO_FILE & {w.partition("=")[0] for w in rest}
    if verb == "hash-object":
        return "-w" not in rest
    asks = _GIT_ASKS.get(verb)
    if asks is None or _GIT_CHANGES & {w.partition("=")[0] for w in rest}:
        return False
    plain = [w for w in rest if not w.startswith("-")]
    if verb in ("symbolic-ref", "config") and len(plain) == 1:
        return True  # a name alone asks for its value
    if verb == "symbolic-ref":
        return False
    if not plain and "" in asks:
        return True
    return bool(rest) and (
        rest[0] in asks or any(w.startswith("-") and w.partition("=")[0] in asks for w in rest)
    )


def _detached(place: Path) -> bool:
    """Whether the checkout ``place`` stands in is on no branch, so a commit moves only it."""
    found = _checkout(place)
    try:
        return found is not None and not (found[0] / "HEAD").read_text(encoding="utf-8").startswith(
            "ref:"
        )
    except (OSError, ValueError):
        return False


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
        add(guard)


def active() -> Guard | None:
    return _ACTIVE[0] if _ACTIVE else None


def own_home(root: Path) -> Path:
    """Where a derived file of the project at ``root`` is kept: ``root``, but for unreviewed code
    its own worktree, which it may write. The file is made again there, never shared."""
    guard = active()
    return guard.tree if guard is not None and Path(root).resolve() == guard.primary else root


def check_at(fd: int, name: str | Path) -> None:
    """For `os.open` with ``dir_fd`` and for a call into C, which no audit event describes:
    refuse to write ``name`` in the open directory ``fd`` when unreviewed code may not."""
    guard = active()
    if guard is None:
        return
    real = guard.resolve(name, fd, follow=False)
    if not guard.allows(real):
        raise guard._refuse(f"write {real}")
