"""Which files a git command of unreviewed code works on, and whether it may (bug B273df54c32).

git is judged by its command line (`unreviewed_words`), by the variables that name its files and
by its repository's own settings. When it cannot be told where git writes, the command is refused.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .unreviewed_words import (
    _GIT_IN_SCRATCH,
    _GIT_ON_FILES,
    _SCRATCH_OPTIONS,
    _git_reads,
    _git_words,
    _known_making,
    _made_at,
    _options,
    _redirects,
    _strange,
    _written_files,
)

#: The variables that send git to other files, besides its repository and its checkout.
_GIT_PLACES = ("GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")
#: The scope `git config` writes to -> the variable that names its file.
_GIT_SETTINGS = {"--global": "GIT_CONFIG_GLOBAL", "--system": "GIT_CONFIG_SYSTEM"}


def _there(path: Path) -> bool:
    """Whether anything is at ``path``, a dangling link included."""
    return path.is_symlink() or path.exists()


def _resolved(path: Path) -> Path:
    """``path`` with symlinks and ".." resolved. A loop of links has no target: the system refuses
    whatever is done through it, so the path itself is judged."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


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
        if (folder / "HEAD").is_file() and (folder / "objects").is_dir():
            return folder, folder  # a repository without a checkout, or a `.git` itself
    return None


def _detached(place: Path) -> bool:
    """Whether the checkout ``place`` stands in is on no branch, so a commit moves only it."""
    found = _checkout(place)
    try:
        return found is not None and not (found[0] / "HEAD").read_text(encoding="utf-8").startswith(
            "ref:"
        )
    except (OSError, ValueError):
        return False


def _sent_to(options: list[tuple[str, str]], env: dict[str, str], option: str, name: str) -> str:
    """Where git is sent by its ``option``, or by the variable ``name``; "" for nowhere."""
    given = next((v for n, v in reversed(options) if n == option), "")  # git takes the last one
    return given or env.get(name, "")


def _set_by_variables(env: dict[str, str]) -> bool:
    """Whether the environment git gets carries a setting that names another checkout."""
    return any(
        (k.startswith("GIT_CONFIG_KEY_") and _redirects(v))
        or (k == "GIT_CONFIG_PARAMETERS" and re.search(r"core\.worktree|include", v, re.I))
        for k, v in env.items()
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


class GitJudge:
    """Judges the git commands of unreviewed code for ``guard``, which knows what it may write."""

    def __init__(self, guard: Any) -> None:
        self.guard = guard

    def check(self, words: list[str], place: Path, env: dict[str, str]) -> bool:
        """Refuse a git command that may write to the project; whether the one let through has
        to be told to leave the project's index as it is."""
        options, verb, rest = _git_words(words)
        for name, value in options:
            if name == "-C":
                place = place / value
        if self._judge_files(place, verb, rest, env):
            return False
        named = _sent_to(options, env, "--git-dir", "GIT_DIR")
        files = _sent_to(options, env, "--work-tree", "GIT_WORK_TREE")
        others = [files, *(_sent_to([], env, "", name) for name in _GIT_PLACES)]
        strange = any(_strange(n, v) for n, v in options) or _set_by_variables(env)
        if verb in ("init", "clone"):
            strange = (
                strange
                or not _known_making(rest)
                or any(_redirects(w.removeprefix("--config=")) for w in rest)
            )
            place, apart = _made_at(place, verb, rest)
            elsewhere = strange or named or any(others) or self._touches_ours(place, [apart])
            if not elsewhere and self._new_repository(place):
                return False
            others.append(apart)
        return self._judge(place, verb, rest, (strange, named, others))

    def _judge_files(self, place: Path, verb: str, rest: list[str], env: dict[str, str]) -> bool:
        """Refuse the files the command is told to write; whether it writes nothing else."""
        told = [_resolved(place / f) for f in _written_files(verb, rest)]
        for real in told:
            if not self.guard.allows(real):
                raise self.guard.refuse(f"git {verb} into {real}")
        if verb == "config" and not told and not _git_reads(verb, rest):
            for option, name in _GIT_SETTINGS.items():
                asked = any(len(w) > len("--g") and option.startswith(w) for w in rest)
                if asked and self._touches_ours(place, [env.get(name, "")]):
                    raise self.guard.refuse(f"git config {option} into {env[name]}")
        return bool(told) and verb in _GIT_ON_FILES

    def _judge(self, place: Path, verb: str, rest: list[str], sent: tuple) -> bool:
        strange, named, others = sent
        # With no checkout named it works on the files of the folder it stands in, whatever
        # repository it names, or on those its repository's settings name.
        checkout = others[0] or _set_checkout(place, named) or "."
        ours = strange or self._works_on_ours(place, named)
        ours = ours or self._touches_ours(place, [checkout, *others])
        elsewhere = strange or bool(named) or any(others)
        if ours and not self.git_allowed(place, verb, rest, elsewhere=elsewhere):
            raise self.guard.refuse(f"git {verb} in {_resolved(place)}")
        return ours and verb in ("status", "diff")

    def _touches_ours(self, place: Path, others: list[str]) -> bool:
        return any(
            p and (p == _UNKNOWN or not self.guard.allows(_resolved(place / p))) for p in others
        )

    def _new_repository(self, place: Path) -> bool:
        return self.guard.allows(_resolved(place)) and not _there(place / ".git")

    def _works_on_ours(self, place: Path, named: str) -> bool:
        """Whether a git command standing in ``place`` works on the real project's repository."""
        if named:
            return _common_of(_resolved(place / named)).is_relative_to(self.guard.git)
        found = _checkout(place)
        return found is not None and found[1] == self.guard.git

    def git_allowed(self, place: Path, verb: str, rest: list[str], *, elsewhere: bool) -> bool:
        if not verb or _git_reads(verb, rest):
            return True
        if elsewhere:
            return False
        if verb == "worktree":
            return self._scratch_worktree(place, rest)
        if not self.guard.in_lane(_resolved(place)) or not _detached(place):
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
        return self.guard.in_lane(_resolved(place / named[0]))
