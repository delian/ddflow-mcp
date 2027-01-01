"""The discard-of-uncommitted-work refusal of the forbidden-command check (split out of `forbidden.py`, r-small-files)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ..adapters import git
from . import guard_runs as GR
from .forbidden_discard_paths import GIT_VALUED as _GIT_VALUED
from .forbidden_discard_paths import (
    checkout_top,
    no_repository,
    opaque,
    reach_events,
    run_dirs,
)

_WRAPPERS = frozenset(
    {
        "sudo", "env", "nohup", "time", "command", "exec", "nice", "xargs", "builtin", "doas",
        "timeout", "setsid", "ionice", "stdbuf",
    }
)  # fmt: skip


#: A data-losing git form in the PRIMARY checkout while `.ddflow/events` holds uncommitted
#: changes: refused only then (Ba34619983b). A branch switch (`git checkout <branch>`) is not a
#: discard of the working tree and is left alone; committing the log first is the way past.
_EVENT_DISCARD_INSTEAD = (
    "commit the event log first: ddflow commits `.ddflow/events` at merge, complete, release "
    "and stop (`[log].commit_events`), so finish at one of those doors, or WIP-commit the "
    "shards yourself, before discarding tracked changes they may hold; or name the paths: a "
    "`git checkout`/`git restore` whose every pathspec lies outside `.ddflow/events` passes, "
    "written out (no variable or glob, in the path or in a `cd`/`-C` before it)"
)


#: The git subcommands whose job is to discard tracked/untracked working-tree changes: they can
#: revert `.ddflow/events/*.jsonl` appends (or delete shards git has not committed) in the primary
#: checkout, which is why they are refused there while shards are uncommitted (Ba34619983b).
_GIT_DISCARD_SUBCOMMANDS = frozenset({"restore", "clean"})
#: The discards whose pathspecs are read path by path (`forbidden_discard_paths`, B6f25cd0579);
#: `git clean` keeps the wider rule: nothing under `.ddflow`, no `-C`.
_PATH_JUDGED = frozenset({"checkout", "restore", "switch"})
#: A revision written with a reflog, upstream or peel selector (`stash@{0}`, `@{-1}`,
#: `main@{u}~2`, `HEAD^{commit}`): braces no shell expands, around no path.
_REVISION = re.compile(
    r"[\w./-]*(?:@\{[\w.:+ -]*\}|\^\{\w*\})(?:[~^]\d*|@\{[\w.:+ -]*\}|\^\{\w*\})*"
)
#: A word that can be a git subcommand or alias; a path such as `.`, `a.md` or `docs/a` is not one.
_SUBCOMMAND = re.compile(r"[A-Za-z][\w-]*")
#: `git restore`'s options whose next word is the tree to restore from.
_RESTORE_SOURCE = frozenset({"-s", "--source"})
#: Any abbreviation of `--pathspec-from-file` git may accept (`--pathspec-file-nul` only goes
#: with it).
_SPECS_FROM_FILE = "--pathspec-f"


#: `git checkout` flags whose value (the NEXT word) is a branch name, not a path. `-t`/`-l`
#: are boolean, not valued, so a valid `git checkout -l -b feature HEAD` stays a branch switch.
_CHECKOUT_VALUED = frozenset({"-b", "-B", "-o", "--orphan"})
#: The short options of `git checkout`/`git switch` that take a value, attached or not
#: (`-bfeature`, `-c feature`): what follows the letter in its word is the value, not flags.
_SHORT_VALUED = "bBcCo"


@dataclass(frozen=True)
class Refusal:
    entry: str  #: the forbidden_commands entry that matched
    command: str  #: the command (one pipeline element) that matched it
    instead: str  #: the safe alternative
    data_aware: bool = False  #: a data-aware refusal (Ba34619983b), not a static-list entry
    gate_run: bool = False  #: a kill of a live gate run's pid (Bdc36133113)
    whole_suite: bool = False  #: a pytest with no target, which runs the whole suite (Bb1af01a9a1)
    path_guard: bool = False  #: a move, delete or truncate of a path under .ddflow (B8844810c49)
    shared_venv: bool = False  #: an install from a worktree into the shared .venv (B1e537cfe24)
    because: str = ""  #: the whole reason, for a guard whose sentence is its own
    failed: str = ""  #: why the check could not run, for a guard that refuses then

    def message(self) -> str:
        if self.because:
            return (
                f"ddflow refused `{self.command}`: {self.because}. Instead: {self.instead}. (A "
                "data-aware guard, not a [hooks].forbidden_commands entry.)"
            )
        if self.failed:
            return (
                f"ddflow refused `{self.command}`: whether it would stop a live gate run could not "
                f"be checked ({self.failed}). Instead: {self.instead}. (A data-aware guard, not a "
                "[hooks].forbidden_commands entry.)"
            )
        if self.path_guard:
            return (
                f"ddflow refused `{self.command}`: {self.entry} would destroy the event log. "
                f"Instead: {self.instead}. (A data-aware guard, not a "
                "[hooks].forbidden_commands entry.)"
            )
        if self.shared_venv:
            return (
                f"ddflow refused `{self.command}`: it would {self.entry}. Instead: "
                f"{self.instead}. (A data-aware guard, not a [hooks].forbidden_commands entry.)"
            )
        if self.whole_suite:
            return (
                f"ddflow refused `{self.command}`: {self.instead}. (A data-aware guard, not a "
                "[hooks].forbidden_commands entry.)"
            )
        if self.gate_run:
            return (
                f"ddflow refused `{self.command}`: {self.entry} names a live gate run. "
                f"Instead: {self.instead}. (A data-aware guard, not a "
                "[hooks].forbidden_commands entry.)"
            )
        if self.data_aware:
            return (
                f"ddflow refused `{self.command}`: {self.entry} would discard uncommitted "
                f"`.ddflow/events` lines. Instead: {self.instead}. (This is a data-aware guard, "
                "not a [hooks].forbidden_commands entry: commit the shards and it lets it through.)"
            )
        return (
            f"ddflow refused `{self.command}`: it matches [hooks].forbidden_commands "
            f"`{self.entry}`. Instead: {self.instead}. (Only the operator can allow it.)"
        )


#: Each wrapper's options that take their value as the next word (`sudo -u root`, `nice -n 5`);
#: its other options (`sudo -n`, `time -p`, `xargs -t`) stand alone.
_VALUED = {
    "sudo": frozenset({"-u", "-g", "-C", "-p", "-h", "-r", "-t", "-U", "-D", "-R", "-T"}),
    "doas": frozenset({"-u", "-C"}),
    "nice": frozenset({"-n"}),
    "env": frozenset({"-u", "-C", "-S"}),
    "xargs": frozenset({"-n", "-I", "-L", "-P", "-s", "-a", "-d", "-E", "-l", "-i"}),
    "timeout": frozenset({"-k", "-s", "--kill-after", "--signal"}),
    "ionice": frozenset({"-c", "-n", "-p", "-P", "-u", "-t"}),
    "stdbuf": frozenset({"-i", "-o", "-e"}),
}


#: The two lines `rev-parse --git-dir --git-common-dir` answers.
_DIR_AND_COMMON = 2

_DURATION = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)[smhd]?")


def _head(words: list[str]) -> list[str]:
    """`words` from the command's own word on: wrappers, their options and values, and
    VAR=x assignments dropped (`timeout 5 cmd` runs `cmd`)."""
    i = 0
    wrapper = ""
    while i < len(words):
        w = words[i]
        if w in _WRAPPERS:
            wrapper = w
            i += 1
        elif "=" in w and not w.startswith("-") and w.split("=")[0].isidentifier():
            i += 1
        elif wrapper and w.startswith("-"):
            i += 2 if w in _VALUED.get(wrapper, ()) else 1
        elif wrapper == "timeout" and _DURATION.fullmatch(w):
            i += 1  # the duration is the wrapper's own word...
            wrapper = "timeout-run"  # ...and only the one: the next word is the command
        else:
            break
    return words[i:]


def _args(head: list[str]) -> list[str]:
    """The words after the command word; for git, after its subcommand too (kept as word 0)."""
    if not head:
        return []
    cmd = head[0].rsplit("/", 1)[-1]
    rest = head[1:]
    if cmd != "git":
        return rest
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        i += 2 if rest[i] in _GIT_VALUED else 1
    return rest[i:]


def checkout_is_primary(cwd: str | Path) -> bool | None:
    """Whether `cwd` is in the primary checkout (not an item's worktree, not outside every
    repository); None when git could not say."""
    r = git.run(cwd or Path.cwd(), "rev-parse", "--git-dir", "--git-common-dir")
    lines = r.out.split("\n")
    if not r.ok or len(lines) < _DIR_AND_COMMON:
        return False if no_repository(r) else None
    return (Path(cwd) / lines[0]).resolve() == (Path(cwd) / lines[1]).resolve()


def is_primary(cwd: str | Path) -> bool:
    """Whether git says `cwd` is in the primary checkout."""
    return checkout_is_primary(cwd) is True


def _elsewhere(cmds: list[list[str]]) -> bool:
    """Whether the command line may act on another checkout than the cwd's (`git -C dir`,
    `--git-dir=...`, `GIT_DIR=... git`, `cd dir && ...`): then the cwd cannot say which one,
    so it is judged as the primary. Only git's own options count, not `make -C`."""
    for c in cmds:
        head = _head(c)
        lead = c[: len(c) - len(head)]  # the assignments in front of the command word
        if head and head[0] in ("cd", "pushd"):
            return True
        if any(w.startswith(("GIT_DIR=", "GIT_WORK_TREE=")) for w in lead):
            return True
        if head and head[0].rsplit("/", 1)[-1] == "git":
            for w in head[1:]:
                if not w.startswith("-"):
                    break  # the subcommand: git's own options are over
                if w.startswith(("-C", "--git-dir", "--work-tree")):
                    return True
    return False


def _dashdash_paths(rest: list[str]) -> list[str] | None:
    """The pathspecs after the ``--`` separator (every following word is a path), or None when
    `rest` has no ``--``. A bare ``--`` yields an empty list: git discards the named paths, and
    with none named the discard is unconstrained."""
    for i, w in enumerate(rest):
        if w == "--":
            return rest[i + 1 :]
    return None


def _touches_events(pathspec: str) -> bool:
    """Whether a git discard `pathspec` may reach ``.ddflow/events``: the whole tree (``.``), or
    a path under ``.ddflow`` (``.ddflow`` itself, ``.ddflow/...``, ``./.ddflow/...``). A git
    pathspec magic foretoken is not parsed past ``:(top)`` (the path root-relative): a negation
    (``:!x``/``:^x``) or any other ``:(...)`` selects a whole set (everything but the name), which
    must stay conservative and read as reaching the tree, not a scoped path."""
    p = pathspec.strip()
    if p.startswith(":"):
        if p.startswith(":(top)"):
            p = p[len(":(top)") :]
        else:
            return True
    # `./`, `././`, `./`+ more segments all mean "this directory" = the whole tree under it.
    while p.startswith("./"):
        p = p[2:]
    if p in ("", "."):
        return True
    # a glob metachar selects a pattern this hook does not resolve; it could match `.ddflow/events`
    if any(ch in p for ch in "*?["):
        return True
    if p == ".ddflow" or p.startswith(".ddflow/"):
        return True
    return "/.ddflow/" in "/" + p.strip("/") + "/"


def _discard_reaches_events(specs: list[str] | None) -> bool:
    """Whether discarding `specs` may lose an event line: it names no path (no ``--``, or a bare
    ``--`` -- unconstrained, so everything), or one of its paths reaches ``.ddflow`` (B3e73cca818)."""
    return not specs or any(_touches_events(p) for p in specs)


def _checkout_positions(rest: list[str]) -> list[str]:
    """The positionals of a `git checkout` with no ``--``: `-b`/`-B`/`-o` take the next word as
    their value (a branch name, not a path); `-t`/`-l` are boolean, so a valid
    `git checkout -l -b feature HEAD` yields one positional."""
    positions: list[str] = []
    i = 0
    while i < len(rest):
        w = rest[i]
        if w in _CHECKOUT_VALUED:
            i += 2
            continue
        if not w.startswith("-"):
            positions.append(w)
        i += 1
    return positions


def _checkout_paths(rest: list[str]) -> list[str]:
    """The positionals of a `git checkout` with no ``--`` that are read as paths; none for a
    branch switch. Every positional is read as a path: a branch name resolves to no log, and
    the one bare word of `cd .ddflow && git checkout events` is the log (B6f25cd0579). A
    leading revision selector (`stash@{0}`, `@{-1}`, `HEAD^{commit}`) is never a path; every
    other word is a pathspec, and an unreadable one (`"$F"`, even alone: it may expand to the
    log) fails closed."""
    positions = _checkout_positions(rest)
    return positions[1:] if positions and _REVISION.fullmatch(positions[0]) else positions


def _abbreviates(word: str, option: str, shortest: int) -> bool:
    """Whether `word` is `option` or a prefix of it git accepts (`--fo` for `--force`)."""
    return len(word) >= shortest and option.startswith(word)


def _forced(rest: list[str]) -> bool:
    """Whether a `git checkout`/`git switch` discards the tree: `--force` or an abbreviation
    of it, `--discard-changes` likewise, or `-f` alone or in a cluster (`-qf`). A cluster is
    read up to the letter that takes a value: the `feature` of `-bfeature` is a branch name."""
    for w in rest:
        if w.startswith("--"):
            if _abbreviates(w, "--force", 3) or _abbreviates(w, "--discard-changes", 4):
                return True
        elif w.startswith("-"):
            flags = w[1:]
            cut = min((flags.index(c) for c in _SHORT_VALUED if c in flags), default=len(flags))
            if "f" in flags[:cut]:
                return True
    return False


def _restore_paths(rest: list[str]) -> list[str] | None:
    """The pathspecs a `git restore` names: every word after ``--`` and every word in front of
    it that is no option (git reads those as pathspecs too; an option's value read as one, the
    `merge` of `--conflict merge`, names no log; the tree of `-s TREE` is skipped). None when
    it names none: unconstrained."""
    cut = rest.index("--") if "--" in rest else len(rest)
    named = [
        w
        for i, w in enumerate(rest[:cut])
        if not w.startswith("-") and not (i and rest[i - 1] in _RESTORE_SOURCE)
    ]
    return named + rest[cut + 1 :] or None


def _hidden_discard(head: list[str], args: list[str]) -> tuple[str, list[str] | None] | None:
    """A git command whose subcommand may be a discard that the line does not show: a word the shell
    expands stands in its place or among the options before it (unquoted it can be several words:
    `git -C $(printf 'x checkout') -- .`), and what follows is no subcommand but paths. None when a
    subcommand is there, or nothing at all follows an unknown one (`git $CMD`)."""
    before = head[1 : len(head) - len(args)]
    if args and opaque(args[0]):
        named = [w for w in args[1:] if not w.startswith("-")]
        return ("checkout", named) if named else None
    if not any(opaque(w) for w in before) or (args and _SUBCOMMAND.fullmatch(args[0])):
        return None
    return "checkout", args or None


def _git_discard(words: list[str]) -> tuple[str, list[str] | None] | None:
    """The git discard subcommand `words` and the pathspecs it names (a list after ``--`` or a
    checkout's positionals; None when the discard is unconstrained), or None when `words` is not
    git, is not a discard, or is a branch switch. `git reset --hard` is the static
    `forbidden_commands` entry's job, not this one."""
    head = _head(words)
    if not head or head[0].rsplit("/", 1)[-1] != "git":
        return None
    args = _args(head)
    if hidden := _hidden_discard(head, args):
        return hidden
    if not args:
        return None
    sub = args[0]
    scoped = args[1:]
    # `--pathspec-from-file` lets git read pathspecs the command line does not show: the discard
    # is then not scoped to the visible paths, so it is unconstrained.
    if sub in (_GIT_DISCARD_SUBCOMMANDS | {"checkout"}) and any(
        w.startswith(_SPECS_FROM_FILE) for w in scoped
    ):
        return sub, None
    if sub == "restore":
        return sub, _restore_paths(scoped)
    if sub in _GIT_DISCARD_SUBCOMMANDS:
        return sub, _dashdash_paths(scoped)
    if sub == "checkout":
        rest = scoped
        specs = _dashdash_paths(rest)
        if specs is not None:
            return "checkout", specs
        # `-f`/`--force` discards regardless of target.
        if _forced(rest):
            return "checkout", None
        if positions := _checkout_paths(rest):
            return "checkout", positions
    if sub == "switch" and _forced(args[1:]):
        return "switch", None
    return None


def _uncommitted_events(cwd: str | Path) -> bool:
    """Whether the checkout at `cwd` holds an event shard git has not committed (new or
    appended); False when there is none, or when git could not tell (B-fails-safe to NOT
    refuse: a transient git error must not block a command the operator relies on)."""
    top = checkout_top(cwd or Path.cwd())
    if not top:
        return False
    entries = git.status(top, ".ddflow/events", untracked="all")
    if entries is None:
        GR.unchecked(f"a discard in {cwd}, because git could not list its uncommitted event lines")
        return False
    return any(e.path.endswith(".jsonl") for e in entries)


def _primary_of(cwd: str) -> list[str]:
    """The primary checkout of the repository `cwd` is a checkout of, when git names one."""
    r = git.run(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    top = str(Path(r.out.strip()).parent) if r.ok and r.out.strip() else ""
    return [top] if top and is_primary(top) else []


def _discard_refusal(
    words: list[str], cwd: str | Path, places: tuple[str, ...] = (), anywhere: bool = False
) -> Refusal | None:
    """A data-losing git form in the primary checkout while `.ddflow/events` holds uncommitted
    changes is a silent loss the static list cannot name (Ba34619983b): the refusal, or None.
    It holds back only when no checkout the command works in is a primary one with uncommitted
    shards (a linked worktree is exempt).

    A `git checkout`/`git restore` is judged by the paths it names (B6f25cd0579): each pathspec
    is read from every place the shell may stand in (`places`; `anywhere` when those are too
    many to follow) through the command's `-C` chain, and the discard clears the guard when
    none of them can reach a `.ddflow/events`. The checkouts judged are the cwd's and those the
    line names (`cd /primary && ...`, `git -C /primary ...` from a worktree), or the cwd's
    primary when the line does not say where git runs (`git -C "$D"`). `git clean` is not
    resolved: a `-C` elsewhere keeps refusing, judged as the cwd's checkout."""
    found = _git_discard(words)
    if found is None:
        return None
    form, specs = found
    here = str(cwd or Path.cwd())
    targets = [here]
    if form in _PATH_JUDGED:
        head = _head(words)
        lead = words[: len(words) - len(head)]
        if not anywhere and not reach_events(specs, lead, head, places, here):
            return None
        dirs = None if anywhere else run_dirs(lead, head, places or (here,))
        # where git runs is not on the line (`git -C "$D"`): it may be the primary of this cwd
        targets += _primary_of(here) if dirs is None else [d for d in dirs if Path(d).is_dir()]
    # `git clean`: paths that all stay outside ``.ddflow`` cannot lose an event line
    # (B3e73cca818); a ``git -C`` elsewhere is not resolved for it and keeps refusing.
    elif not _discard_reaches_events(specs) and not _elsewhere([words]):
        return None
    if any(_loses_events(t) for t in dict.fromkeys(targets)):
        return Refusal(form, " ".join(words)[:200], _EVENT_DISCARD_INSTEAD, True)
    return None


def _loses_events(tree: str) -> bool:
    """Whether a discard in the checkout at `tree` could lose event lines. What git cannot say is
    noted, not refused: a git error must not block a command the operator relies on."""
    primary = checkout_is_primary(tree)
    if primary is None:
        GR.unchecked(f"a discard in {tree}, because git could not say which checkout it is")
    return bool(primary) and _uncommitted_events(tree)
