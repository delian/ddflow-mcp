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

#: git commands that only read, with any argument but those of `_GIT_CHANGING`; a file they are
#: told to write is judged by itself (`_written_files`).
_GIT_READS = frozenset(
    "annotate archive blame cat-file check-attr check-ignore check-mailmap check-ref-format cherry "
    "count-objects describe diff diff-files diff-index diff-tree fmt-merge-msg for-each-ref grep "
    "help interpret-trailers log ls-files ls-remote ls-tree merge-base name-rev patch-id "
    "range-diff rev-list rev-parse shortlog show show-branch show-ref status var version "
    "whatchanged".split()
)
#: The beginnings of options that make one of them write after all (git takes `--in` as well).
_GIT_CHANGING = {
    "interpret-trailers": ("--in", "--trim"),
    "describe": ("--dirty", "--broken"),  # they write the index, and cannot be told not to
}
#: git commands that read or write: a question is a call whose every option is listed here ("="
#: after a name: it takes the next word unless its value is attached) and whose words fit
#: `_question`. Any other form is refused, one this list does not know included.
_GIT_ASKS: dict[str, frozenset[str]] = {
    "branch": frozenset(
        "--list -l --show-current --contains= --no-contains= --merged= --no-merged= --points-at= "
        "--format= --sort= -a --all -r --remotes -v -vv --verbose --no-color --no-column".split()
    ),
    "config": frozenset(
        "--get --get-all --get-regexp --get-urlmatch --list -l -z --null --name-only --show-origin "
        "--show-scope --type= --bool --int --path --local --global --system --worktree --file= -f= "
        "--default= --includes --no-includes".split()
    ),
    "notes": frozenset(["--ref="]),
    "reflog": frozenset("--format= --pretty= --date= -n= --all --no-abbrev".split()),
    "remote": frozenset("-v --verbose --all --push -n".split()),
    "stash": frozenset("--format= --pretty= --date= -p --stat --name-only --name-status".split()),
    "submodule": frozenset("--recursive --cached --quiet -q".split()),
    "symbolic-ref": frozenset("--short -q --quiet --recurse --no-recurse".split()),
    "tag": frozenset(
        "--list -l --contains= --no-contains= --merged= --no-merged= --points-at= --format= "
        "--sort= -n --no-color --no-column".split()
    ),
    "worktree": frozenset("--porcelain -z -v --verbose".split()),
}
#: For those that name what they do by their first word: the words that ask.
_FIRST_WORD = {
    "notes": ("list", "show"),
    "reflog": ("show", "exists"),
    "remote": ("get-url", "show"),
    "stash": ("list", "show"),
    "submodule": ("status",),
    "worktree": ("list",),
}
#: What makes `branch NAME`, `tag NAME` or `config KEY VALUE` a question and not a change.
_ASKED = {
    "branch": (
        "--list",
        "-l",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
    ),
    "tag": (
        "--list",
        "-l",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
    ),
    "config": ("--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"),
}
#: What git may do inside a temporary detached worktree of the lane: it moves that worktree's own
#: HEAD, index and files, and no name (branch, tag, stash) the other checkouts share.
_GIT_IN_SCRATCH = frozenset("add cherry-pick commit merge reset".split())
#: The options `worktree add` and `worktree remove` may have there; one that is not
#: listed may make a branch, in one of several spellings.
_SCRATCH_OPTIONS = frozenset("--detach --quiet -q --force -f --no-checkout --".split())
#: The options of `git init` and `git clone`: those that take the next word, and the others.
_MAKING_VALUED = frozenset(
    "-b --initial-branch --branch --template -o --origin --depth --reference --filter -c --config "
    "-j --jobs -u --upload-pack --object-format --ref-format --shallow-since "
    "--shallow-exclude --bundle-uri --server-option --revision".split()
)
_MAKING_PLAIN = frozenset(
    "-q --quiet --bare --mirror --shared -s -l --local --no-local --no-hardlinks --no-checkout -n "
    "--single-branch --no-single-branch --no-tags --tags -v --verbose --progress --recursive "
    "--recurse-submodules --dissociate --sparse --shallow-submodules --reject-shallow".split()
)
#: git's own options: those that take the next word, and those that change nothing. A call with
#: any other is refused: where it works could not be told.
_GIT_VALUED = frozenset("-C -c --git-dir --work-tree --namespace --config-env".split())
_GIT_PLAIN = frozenset(
    "--no-pager -P -p --paginate --no-optional-locks --literal-pathspecs --no-replace-objects "
    "--glob-pathspecs --noglob-pathspecs --icase-pathspecs --bare --version --help -h -v "
    "--exec-path --html-path --info-path --man-path --no-lazy-fetch".split()
)


#: The variables that send git to other files, besides its repository and its checkout.
_GIT_PLACES = ("GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")
#: Those that name the files `git config --global` and `--system` write.
_GIT_SETTINGS = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM")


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
    if mode == "memory":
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


def _common_of(gitdir: Path) -> Path:
    """The common directory of the repository that ``gitdir`` names: a `.git` file leads to it,
    and so does the directory git keeps for a linked worktree."""
    if gitdir.is_file():
        found = _pointer(gitdir.parent) if gitdir.name == ".git" else None
        return found[1] if found else gitdir
    try:
        shared = (gitdir / "commondir").read_text(encoding="utf-8", errors="surrogateescape")
    except (OSError, ValueError):
        return gitdir
    return _resolved(gitdir / shared.strip())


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
        return self._refuse(f"{event.partition('.')[2]} {real}")

    def check_open(self, path: Any, flags: Any) -> None:
        if isinstance(path, int) or not isinstance(flags, int) or not flags & _WRITES:
            return
        if get_ident() in _ASKED_ALREADY:
            return  # `_open_checked` knows the directory this path is relative to
        real = self.resolve(path)
        if not self.allows(real):
            raise self._refuse(f"open {real} for writing")

    def check_database(self, name: Any) -> None:
        path, only_reads = database_file(name)
        if path and not only_reads and not self.allows(self.resolve(path)):
            raise _database_refusal(str(self._refuse(f"open the database {path}")))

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
            self.check_git(words[1:], place, env)

    def check_git(self, words: list[str], place: Path, env: Any) -> None:
        options, verb, rest = _git_words(words)
        for name, value in options:
            if name == "-C":
                place = place / value
        if self._judge_files(place, verb, rest, env):
            return
        named = _sent_to(options, env, "--git-dir", "GIT_DIR")
        files = _sent_to(options, env, "--work-tree", "GIT_WORK_TREE")
        others = [files, *(_sent_to([], env, "", name) for name in _GIT_PLACES)]
        strange = any(_strange(n, v) for n, v in options) or _set_by_variables(env)
        if verb in ("init", "clone"):
            strange = strange or not _known_making(rest) or any(map(_redirects, rest))
            place, apart = _made_at(place, verb, rest)
            others.append(apart)
            if not (strange or named or any(others)) and self._new_repository(place):
                return
        self._judge_git(place, verb, rest, env, (strange, named, others))

    def _judge_files(self, place: Path, verb: str, rest: list[str], env: Any) -> bool:
        """Refuse the files the command is told to write; whether it writes nothing else."""
        told = [_resolved(place / f) for f in _written_files(verb, rest)]
        for real in told:
            if not self.allows(real):
                raise self._refuse(f"git {verb} into {real}")
        settings = [_sent_to([], env, "", name) for name in _GIT_SETTINGS]
        if self._touches_ours(place, settings) and not (told or _git_reads(verb, rest)):
            raise self._refuse(f"git {verb} with settings kept there")
        return bool(told) and verb == "config"

    def _judge_git(self, place: Path, verb: str, rest: list[str], env: Any, sent: tuple) -> None:
        strange, named, others = sent
        # With no checkout named it works on the files of the folder it stands in, whatever
        # repository it names, or on those its repository's settings name.
        checkout = others[0] or _set_checkout(place, named) or "."
        ours = strange or self._works_on_ours(place, named)
        ours = ours or self._touches_ours(place, [checkout, *others])
        elsewhere = strange or bool(named) or any(others)
        if ours and not self.git_allowed(place, verb, rest, elsewhere=elsewhere):
            raise self._refuse(f"git {verb} in {_resolved(place)}")
        if ours and verb in ("status", "diff"):
            _leave_the_index(env)

    def _touches_ours(self, place: Path, others: list[str]) -> bool:
        return any(p and (p == _UNKNOWN or not self.allows(_resolved(place / p))) for p in others)

    def _new_repository(self, place: Path) -> bool:
        return self.allows(_resolved(place)) and not _there(place / ".git")

    def _works_on_ours(self, place: Path, named: str) -> bool:
        """Whether a git command standing in ``place`` works on the real project's repository."""
        if named:
            return _common_of(_resolved(place / named)).is_relative_to(self.git)
        found = _checkout(place)
        return found is not None and found[1] == self.git

    def git_allowed(self, place: Path, verb: str, rest: list[str], *, elsewhere: bool) -> bool:
        if not verb or _git_reads(verb, rest):
            return True
        if elsewhere:
            return False
        if verb == "worktree":
            return self._scratch_worktree(place, rest)
        if not self._in_lane(_resolved(place)) or not _detached(place):
            return False
        return verb in _GIT_IN_SCRATCH

    def _scratch_worktree(self, place: Path, rest: list[str]) -> bool:
        """`worktree add --detach` and `worktree remove` of a tree in the lane's folder. Not
        `prune`: it drops the registration of every worktree whose folder is missing, not only
        the lane's; the installed ddflow prunes."""
        named = [w for w in rest[1:] if not w.startswith("-")]
        if not named or rest[0] not in ("add", "remove"):
            return False
        if any(w not in _SCRATCH_OPTIONS for w in _options(rest)):
            return False
        if rest[0] == "add" and "--detach" not in rest:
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
            self.check_process(*args[:4])


def _env() -> Any:
    from .env import DEFAULT

    return DEFAULT


def _sent_to(options: list[tuple[str, str]], env: Any, option: str, variable: str) -> str:
    """Where git is sent by its ``option``, or by the environment it gets; "" for nowhere."""
    if given := next((v for n, v in reversed(options) if n == option), ""):
        return given  # git takes the last one
    if env is None:
        return _env().get(variable) or ""
    return next((os.fsdecode(v) for k, v in env.items() if os.fsdecode(k) == variable), "")


def _options(words: list[str]) -> list[str]:
    """The options among ``words``: what follows "--" is no option."""
    end = words.index("--") if "--" in words else len(words)
    return [w for w in words[:end] if w.startswith("-")]


def _strange(name: str, value: str) -> bool:
    """An option of git's own that this guard does not know, or one that sends it to other files."""
    if name not in _GIT_VALUED and name not in _GIT_PLAIN:
        return True
    return name == "--config-env" or (name == "-c" and _redirects(value))


def _redirects(setting: str) -> bool:
    """Whether a setting names another checkout, or a file that may name one."""
    return setting.lower().startswith(("core.worktree", "include"))


def _set_by_variables(env: Any) -> bool:
    """Whether the environment git gets carries such a setting."""
    if env is None:
        given = _env().snapshot().items()
    else:
        given = [(os.fsdecode(k), os.fsdecode(v)) for k, v in env.items()]
    return any(
        (k.startswith("GIT_CONFIG_KEY_") and _redirects(v))
        or (k == "GIT_CONFIG_PARAMETERS" and re.search(r"core\.worktree|include", v, re.I))
        for k, v in given
    )


def _set_checkout(place: Path, named: str) -> str:
    """The checkout the settings of a repository name (`core.worktree`), "" for none. One that
    takes settings from other files may name any: the root stands for it, which is refused."""
    found = None if named else _checkout(place)
    gitdir = _resolved(place / named) if named else found[1] if found else None
    if gitdir is None:
        return ""
    try:
        text = (gitdir / "config").read_text(encoding="utf-8", errors="surrogateescape")
    except (OSError, ValueError):
        return ""
    if re.search(r"^\s*\[\s*include", text, re.I | re.M):
        return _UNKNOWN
    core = "\n".join(re.findall(r"^\s*\[core\]([^\[]*)", text, re.I | re.M))
    values = re.findall(r"^\s*worktree\s*=(.*)", core, re.I | re.M)
    if not values:
        return ""
    plain = re.fullmatch(r'\s*("?)([^"#;\\]+)\1\s*', values[-1])
    return str(gitdir / plain[2].strip()) if plain else _UNKNOWN


#: A checkout that cannot be told.
_UNKNOWN = "?"


def _written_files(verb: str, rest: list[str]) -> list[str]:
    """The files a git command is told to write, its answer or a setting, by the option of `verb`
    that names one: attached to it, or the next word. A long option may be shortened."""
    if verb == "config" and _git_reads(verb, rest):
        return []
    long, shortest, short = _NAMES_A_FILE.get(verb, ("--output", len("--output"), ""))
    files = []
    for at, word in enumerate(rest):
        name, attached, value = word.partition("=")
        following = rest[at + 1 : at + 2]
        if name.startswith("--"):
            if len(name) >= shortest and long.startswith(name):
                files += [value] if attached else following
        elif short and word.startswith(short):
            files += [word[len(short) :]] if word != short else following
    return files


#: verb -> (the long option that names a file it writes, the fewest letters git takes for it, the
#: short one). Every other verb has `--output`, never shortened.
_NAMES_A_FILE = {
    "archive": ("--output", len("--o"), "-o"),
    "config": ("--file", len("--fil"), "-f"),
}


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


def _made_at(place: Path, verb: str, rest: list[str]) -> tuple[Path, str]:
    """(the folder `git init` or `git clone` called in ``place`` makes, the folder it keeps the
    repository in when that is named apart)."""
    apart = ""
    for at, word in enumerate(rest):
        name, attached, value = word.partition("=")
        if name.startswith("--se"):  # --separate-git-dir, which git takes shortened
            apart = value if attached else "".join(rest[at + 1 : at + 2])
    named, left = [], iter(rest)
    for word in left:
        if word in _MAKING_VALUED or (word.startswith("--se") and "=" not in word):
            next(left, "")
        elif not word.startswith("-"):
            named.append(word)
    apart = str(place / apart) if apart else ""
    if verb == "init":
        return place / (named[0] if named else "."), apart
    source = named[0].rstrip("/") if named else "."
    made = named[1] if len(named) > 1 else Path(source).name.removesuffix(".git")
    return place / made, apart


def _known_making(rest: list[str]) -> bool:
    """Whether every option of an `init` or `clone` is one whose words are told apart here."""
    return all(
        w.partition("=")[0] in _MAKING_VALUED
        or w.partition("=")[0] in _MAKING_PLAIN
        or w.startswith("--se")
        for w in _options(rest)
    )


def _git_reads(verb: str, rest: list[str]) -> bool:
    if verb in _GIT_READS:
        return not any(
            w.startswith(_GIT_CHANGING.get(verb, ("--in-place",))) for w in _options(rest)
        )
    if verb == "hash-object":
        # `-w` writes the object, alone or among other letters; what follows "t" is a type's name.
        short = [w for w in _options(rest) if not w.startswith("--")]
        return not any("w" in w.partition("t")[0] for w in short)
    known = _GIT_ASKS.get(verb)
    return known is not None and _question(verb, rest, known)


def _question(verb: str, rest: list[str], known: frozenset[str]) -> bool:
    """Whether every option is known to ask, and the words left are those of a question."""
    asked, words, left = set(), [], iter(rest)
    for word in left:
        name, attached, _value = word.partition("=")
        if not word.startswith("-"):
            words.append(word)
        elif f"{name}=" in known:
            asked.add(name)
            if not attached:
                next(left, "")
        elif word in known:
            asked.add(word)
        else:
            return False
    if verb in _FIRST_WORD:
        return words[0] in _FIRST_WORD[verb] if words else verb not in ("stash", "worktree")
    if verb == "symbolic-ref":
        return len(words) == 1
    if asked & set(_ASKED[verb]):
        return True
    # A key alone asks for its value; the name of a branch or a tag alone makes it.
    return len(words) == 1 if verb == "config" else not words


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
        raise guard._refuse(f"write {real}")
