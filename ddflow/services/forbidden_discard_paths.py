"""Whether the pathspecs a `git checkout` / `git restore` names can reach `.ddflow/events`.

Split out of `forbidden_discard.py` (r-small-files). The discard guard refused every such
command while an event shard was uncommitted unless its paths stayed out of `.ddflow`
altogether, and any `git -C <dir>` form whatever it named (B6f25cd0579). Here each pathspec is
read the way git reads it: relative to the directory git runs in (the shell's place, then the
`-C` chain), or to the top of that checkout for `:(top)`. Only a path that is the log, lies in
it, or is a directory above it can lose an event line. What cannot be read (a variable, a
brace or glob pattern, other pathspec magic, `--git-dir`, `GIT_DIR=`) reaches it: fail closed.
One reader for every harness's hook: it sees the command line and a directory, nothing else.
"""

from __future__ import annotations

import itertools
import posixpath
from collections.abc import Sequence
from pathlib import Path

from ..adapters import git
from . import guard_runs as GR

#: The log's place in a checkout, as path components.
_LOG = (".ddflow", "events")
#: Characters of a word the shell or git expands into paths this reader does not see: a
#: variable or substitution, a brace list, a glob, an extended glob's parentheses.
_OPAQUE = frozenset("$`{}*?[()")
#: What stands in a line for an unquoted substitution: words, or the part of one, that the line does
#: not show (B1915a5d7f5). Every guard reads `$` as a variable and `?` as a pattern, and a quote
#: that follows it starts as it did (a lone `$` would make `$'...'` of it).
UNSEEN = "$?"
#: What a word ends with when the splitter cut an extended glob (`@(a|b)`, `!(a)`, `+(a)`).
_EXTGLOB_LEADERS = ("@", "!", "+")
#: The pathspec magic that only anchors the path at the top of the checkout.
_TOP = ":(top)"
#: git's global options that move it to another repository or work tree than `-C` names.
_REPO_OPTIONS = ("--git-d", "--work-t")  # read by prefix: any spelling fails closed
#: The shell builtins that move it to another directory.
MOVES = frozenset({"cd", "pushd"})
_REPO_ENV = ("GIT_DIR=", "GIT_WORK_TREE=")
#: A wrapper's own change of directory (`env -C dir`, `env --chdir=dir`, `sudo -D dir`).
_WRAPPER_CHDIR = ("-C", "-D", "--chdir")
#: The wrapper that appends words read from stdin to the command.
_STDIN_ARGS = "xargs"
#: git's global options that take their value as the NEXT word.
GIT_VALUED = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"})


def opaque(word: str) -> bool:
    """Whether `word` is not a plain path: it expands (variable, brace, glob, `~`) or is empty."""
    if not word.strip() or word.startswith("~") or _OPAQUE.intersection(word):
        return True
    # an extended glob (`.ddflow/@(events|x)`) reaches here cut at its parenthesis
    return word.endswith(_EXTGLOB_LEADERS)


def moves_unreadably(head: list[str]) -> bool:
    """Whether the command `head` is a `cd`/`pushd` to a directory the line does not name:
    no target (home), `-` (the previous one), or a word the shell expands (`cd "$D/.."`)."""
    if not head or head[0] not in MOVES:
        return False
    targets = [w for w in head[1:] if w == "-" or not w.startswith(("-", "+"))]
    return not targets or any(w == "-" or opaque(w) for w in targets)


def run_dirs(lead: list[str], head: list[str], places: Sequence[str]) -> list[str] | None:
    """The directories git may run in: each of `places` (where the shell may stand) followed
    through the command's `-C` chain. None when the line does not say: a `--git-dir` or
    `--work-tree`, a `GIT_DIR=`/`GIT_WORK_TREE=` assignment, a wrapper that
    changes directory or feeds it more words (`xargs`), a `-C` whose value is missing, attached (`-Cdir`) or not a plain path. `lead` is the words
    in front of the command word (assignments, wrappers), `head` the command from `git` on."""
    if any(w.startswith(_REPO_ENV) or w.startswith(_WRAPPER_CHDIR) for w in lead):
        return None
    if _STDIN_ARGS in lead:
        return None  # `xargs git checkout -- a` names more paths than the line shows
    chain: list[str] = []
    rest = head[1:]
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        w = rest[i]
        if w == "-C":
            if i + 1 >= len(rest) or opaque(rest[i + 1]):
                return None
            chain.append(rest[i + 1])
        elif w.startswith(("-C", *_REPO_OPTIONS)):
            return None
        i += 2 if w in GIT_VALUED else 1
    return [posixpath.join(p, *chain) for p in places]


def _parts(path: str) -> list[str]:
    """`path` normalised (no `.`, `..` or doubled `/`) as case-folded components: a
    case-insensitive file system, or `--icase-pathspecs`, reads `.DDFLOW/Events` as the log."""
    return [p.casefold() for p in posixpath.normpath(path).split("/") if p]


def _names_a_log(parts: list[str]) -> bool:
    """Whether the path is a `.ddflow/events`, lies inside one, or is a `.ddflow` directory."""
    return parts[-1:] == [_LOG[0]] or _LOG in itertools.pairwise(parts)


def no_repository(r: git.GitResult) -> bool:
    """Whether git ANSWERED that there is no repository here, as opposed to failing: a `.git`
    file naming a repository that is gone, a directory that is gone or a timeout say nothing."""
    return not r.ok and r.err.startswith("fatal: not a git repository (or any")


def checkout_top(place: str | Path) -> str:
    """The top of the checkout holding `place`, or '' when git cannot say (no such directory,
    not a checkout)."""
    if not Path(place).is_dir():
        return ""
    r = git.run(place, "rev-parse", "--show-toplevel")
    if not r.ok and not no_repository(r):
        GR.unchecked(f"a discard in {place}, because git could not name its checkout")
    return r.out.strip() if r.ok else ""


def _is_or_holds(parts: list[str], logs: list[list[str]]) -> bool:
    """Whether the path of `parts` names a log, or is the directory of one of `logs` or one
    above it."""
    return _names_a_log(parts) or any(log[: len(parts)] == parts for log in logs)


def _reaches_from(spec: str, here: str, top: str, logs: list[list[str]]) -> bool:
    """Whether `spec`, read by a git running in `here` (a resolved directory of the checkout
    at `top`, '' when git names none), can reach one of `logs` or any `.ddflow/events`."""
    if spec.startswith(_TOP):
        if not top:
            return True  # anchored at a top git cannot name
        spec, here = spec[len(_TOP) :].lstrip("/"), top
    elif spec.startswith(":"):
        return True  # other magic selects a set (`:!x`, `:(glob)`), not one path
    if opaque(spec):
        return True
    full = posixpath.join(here, spec)
    # as written, and with its symbolic links followed: git reads `/link/to/checkout` as the tree
    return _is_or_holds(_parts(full), logs) or _is_or_holds(_parts(str(Path(full).resolve())), logs)


def reach_events(
    specs: list[str] | None,
    lead: list[str],
    head: list[str],
    places: Sequence[str],
    cwd: str | Path,
) -> bool:
    """Whether a discard of `specs` by the git command `head` can lose an event line. True
    when it names no path (unconstrained), when where git runs cannot be read, or when any
    pathspec, read from any place the shell may stand in, reaches a `.ddflow/events`: that of
    the checkout git runs in, or of the one at `cwd` the guard protects. `places` empty means
    the shell's place is not known beyond `cwd`."""
    if not specs:
        return True
    dirs = run_dirs(lead, head, places or (str(cwd),))
    if dirs is None:
        return True
    guarded = checkout_top(cwd)
    for d in dict.fromkeys(dirs):
        here = str(Path(d).resolve())
        top = checkout_top(here)
        logs = [_parts(posixpath.join(str(Path(t).resolve()), *_LOG)) for t in (top, guarded) if t]
        if any(_reaches_from(s, here, top, logs) for s in specs):
            return True
    return False
