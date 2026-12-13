"""The event log is protected by its PATH, not by one spelling of `rm -rf` (B8844810c49).

Two readings added to the forbidden-command check (split out of `forbidden.py`):

* the short flags of one command are one set whatever the spelling: `rm -r -f`, `rm -fr` and
  the long spellings of the same two flags are `rm -rf` to an entry such as `rm -rf .ddflow`;
* a command that moves, unlinks, shreds or truncates a path under `.ddflow/`, a recursive `rm`
  of `.ddflow` or any `rm` in `.ddflow/events`, or `find ... -delete`/`-exec rm`/`git clean`
  over one, is refused as data loss (scratch under `.ddflow/local` and `.ddflow/worktrees` is
  still removable with `rm`) (a data-aware guard, lifted with
  `DDFLOW_HOOKS_ALLOW=ddflow-dir` or the entry text `mv .ddflow`; `all` lifts it too).

Not read: a path built at run time or hidden behind a glob (`.dd*`), a shell redirection
(`> .ddflow/events/x`), `cp /dev/null`, `rsync --delete`, a `find .` that sweeps the directory
by position, and an interpreter's own file calls (`python -c`). A symlink and `CDPATH` are not
read.
"""

from __future__ import annotations

import posixpath
import re

from .forbidden_compound import find_parts
from .forbidden_discard import Refusal, _args, _head

PROTECTED = ".ddflow"
#: The lift name of the whole path guard (`DDFLOW_HOOKS_ALLOW=ddflow-dir`).
LIFT = "ddflow-dir"
#: The place of a shell that may stand in any directory (too many moves to follow).
ANYWHERE = "/.ddflow/events"

#: Commands whose arguments are paths they move, empty or destroy.
_DESTROYERS = frozenset({"mv", "unlink", "shred", "truncate"})
#: A long `rm` flag is the short flag of the same letter.
_RM_LONG = {"--recursive": "r", "--force": "f"}
#: Per command, the letters and long names of the options whose next word is a value (a number,
#: a suffix, a pattern), not a path.
_VALUE_FLAGS = {
    "truncate": ("sr", {"--size", "--reference"}),
    "shred": ("ns", {"--iterations", "--size", "--random-source"}),
    "mv": ("S", {"--suffix"}),
    "git": ("e", {"--exclude"}),
}
#: The log's own directory: a single shard removed from it is lost history too.
_EVENTS = "events"
_INSTEAD = (
    "`.ddflow/` holds the event log, the source of truth: change it through ddflow commands "
    "(an operator who means it runs the line themselves, or lifts it: DDFLOW_HOOKS_ALLOW=ddflow-dir)"
)


def merge_short_flags(head: list[str]) -> list[str]:
    """`head` with ONE extra word, the union of its separate short flags (`rm -r -f` gains
    `-rf`; a long `--recursive` counts as `r` for rm), put where the first of them stood. An
    entry's flag word then matches however the flags were split. `git` is left alone: its
    options take values."""
    if not head or head[0].rsplit("/", 1)[-1] == "git":
        return head
    rm = head[0].rsplit("/", 1)[-1] == "rm"
    letters: list[str] = []
    first = -1
    flags = 0
    for i, w in enumerate(head[1:], 1):
        if w == "--":
            break
        if rm and w in _RM_LONG:
            got = _RM_LONG[w]
        elif w.startswith("-") and not w.startswith("--") and w[1:].isalpha():
            got = w[1:]
        else:
            continue
        letters.extend("r" if rm and c == "R" else c for c in got)
        flags += 1
        first = first if first >= 0 else i
    if flags <= 1:  # one flag word alone is already a whole set
        return head
    return [*head[:first], "-" + "".join(dict.fromkeys(letters)), *head[first:]]


def _parts(word: str) -> list[str]:
    """The path components of `word` with `.` and `..` resolved by position (`.ddflow/local/../events`
    is `.ddflow/events`), an option's `=value` taken for the path (`--target-directory=.ddflow`)."""
    if word.startswith("--") and "=" in word:
        word = word.split("=", 1)[1]
    return [p for p in posixpath.normpath(word).split("/") if p not in {"", "."}] if word else []


def reaches(word: str) -> bool:
    """Whether the path `word` is `.ddflow` or lies under it (`./.ddflow/events`, `~/x/.ddflow`)."""
    return PROTECTED in _parts(word) or PROTECTED in word.split("/")


def _climbs_out(word: str) -> bool:
    """Whether `word` leaves `.ddflow` upward and ends at the directory that holds it or above
    (`.ddflow/events/..`, `.ddflow/../scratch/..`), not one that goes on into a sibling
    (`.ddflow/../scratch`). Read by depth, so the spelling of the way back does not matter."""
    word = word.split("=", 1)[1] if word.startswith("--") and "=" in word else word
    stack: list[str] = []
    depth = 0
    left_at: int | None = None  #: the shallowest depth a `.ddflow` was left at
    for c in (c for c in word.split("/") if c not in {"", "."}):
        if c != "..":
            stack.append(c)
            depth += 1
            continue
        depth -= 1
        if stack and stack[-1] != "..":
            gone = stack.pop()
            if gone == PROTECTED:
                left_at = depth if left_at is None else min(left_at, depth)
        else:
            stack.append(c)
    return left_at is not None and depth <= left_at


def _innermost(parts: list[str]) -> int:
    """The index of the last `.ddflow`: a lane's tree has its own, below the outer one."""
    return len(parts) - 1 - parts[::-1].index(PROTECTED)


def _log_part(word: str) -> bool:
    """Whether `word` is `.ddflow` itself or lies in its event log (`.ddflow/events/...`), not
    the scratch under it (`.ddflow/local`, `.ddflow/worktrees`) that clean-ups remove."""
    parts = _parts(word)
    if PROTECTED not in parts:
        return _climbs_out(word)
    after = parts[_innermost(parts) + 1 :]
    return not after or after[0] == _EVENTS


def _rm_hits(args: list[str]) -> bool:
    """An `rm` that removes `.ddflow` or its event log: `-r`/`-R`/`--recursive` on the
    directory (`rm -rf` is an entry of its own; this adds the split, capital and force-less
    spellings), or any `rm` of a shard inside `.ddflow/events`."""
    flags: list[str] = []
    targets: list[str] = []
    for i, a in enumerate(args):
        if a == "--":
            targets.extend(args[i + 1 :])
            break
        (flags if a.startswith("-") else targets).append(a)
    recursive = any(
        a == "--recursive" or (not a.startswith("--") and ("r" in a or "R" in a)) for a in flags
    )
    return any(_log_part(a) and (recursive or _EVENTS in _parts(a)) for a in targets)


def _find_entry(head: list[str]) -> str:
    """The entry a `find` over the log matches: `-delete`, or an action that removes or moves."""
    paths, actions, delete = find_parts(head)
    if delete and any(reaches(p) for p in paths):
        return f"find {PROTECTED} -delete"
    destroys = any(a and a[0].rsplit("/", 1)[-1] in _DESTROYERS | {"rm"} for a in actions)
    if destroys and any(_log_part(p) for p in paths):
        return f"find {PROTECTED} -exec rm"
    return ""


def _dry(arg: str) -> bool:
    """`--dry-run`, or a short cluster that holds `n` before any `-e` (whose value is the rest of
    the word: `-femaint.notes` is `-f -e maint.notes`, not a dry run)."""
    if arg == "--dry-run":
        return True
    if not arg.startswith("-") or arg.startswith("--"):
        return False
    return "n" in arg[1:].split("e", 1)[0]


def _clean_entry(head: list[str]) -> str:
    """The entry a `git clean` over the log matches (a dry run `-n` is allowed)."""
    args = _args(head)
    dry = any(_dry(a) for a in args)
    if args[:1] == ["clean"] and not dry and any(reaches(a) for a in args[1:]):
        return f"git clean {PROTECTED}"
    return ""


def _entry(head: list[str]) -> str:
    """The path-guard entry the command `head` matches, or ''."""
    name = head[0].rsplit("/", 1)[-1]
    if name in _DESTROYERS:
        return f"{name} {PROTECTED}" if any(reaches(a) for a in head[1:]) else ""
    if name == "rm":
        return f"rm -r {PROTECTED}" if _rm_hits(head[1:]) else ""
    if name == "find":
        return _find_entry(head)
    return _clean_entry(head) if name == "git" else ""


def _in_a_worktree(parts: list[str]) -> bool:
    """Whether the path lies in a tree under `.ddflow/worktrees/` and not in that tree's own
    `.ddflow`: ordinary code, where every lane works."""
    last = _innermost(parts)
    return parts[last + 1 : last + 2] == ["worktrees"] and len(parts) > last + 2


def _resolved(word: str, cwd: str) -> str:
    """`word` as `cwd` sees it when that is a protected place, else `word` as written. From
    `ANYWHERE` no `..` leads out: the word may be the log itself."""
    if cwd == ANYWHERE:
        return ANYWHERE
    full = posixpath.normpath(posixpath.join(cwd, word))
    parts = full.split("/")
    return full if PROTECTED in parts and not _in_a_worktree(parts) else word


def _takes_a_value(name: str, flag: str) -> bool:
    """Whether the command `name` reads the word after `flag` as its value (`-n`, `-un`). A
    value written in the same word (`-ebuild`, `--suffix=.bak`) takes nothing further."""
    letters, long_names = _VALUE_FLAGS.get(name, ("", set()))
    if flag.startswith("--"):
        return flag in long_names
    cluster = flag[1:] if flag.startswith("-") else ""
    return bool(cluster) and cluster[-1] in letters and not set(cluster[:-1]) & set(letters)


def _values(head: list[str]) -> set[int]:
    """The indices of the words that are some option's value. Read left to right: a word
    taken as a value is not an option itself (`-S -S name`)."""
    name = head[0].rsplit("/", 1)[-1]
    taken: set[int] = set()
    for i, w in enumerate(head[1:], 1):
        if w == "--":
            break
        if i not in taken and _takes_a_value(name, w):
            taken.add(i + 1)
    return taken


def _value_in_word(name: str, word: str) -> bool:
    """Whether `word` is a long option that carries its value (`--reference=FILE`)."""
    flag, eq, _ = word.partition("=")
    return bool(eq) and flag in _VALUE_FLAGS.get(name, ("", set()))[1]


def _first_operand(head: list[str]) -> int:
    """The index of the first word that may be a path: after `git`'s subcommand, else 1."""
    if head[0].rsplit("/", 1)[-1] != "git":
        return 1
    return len(head) - len(_args(head)) + 1


#: `mv`'s destination written in the option's own word (`--target=DIR`, `-ftDIR`).
_TARGET = re.compile(r"(--t[a-z-]*=|-[bfinuvTZ]*t)(.+)")


def _attached(name: str, word: str, cwd: str) -> str:
    """`word` with the `mv` destination inside it resolved like any path operand."""
    got = _TARGET.fullmatch(word) if name == "mv" else None
    if got is None:
        return word
    full = _resolved(got[2], cwd)
    return word if full == got[2] else got[1] + full


def _with_start(head: list[str], cwd: str) -> list[str]:
    """`head` with the `.` a `find` with no start path works on, or a `git clean` with no
    pathspec where `cwd` is the log (scratch under `.ddflow` stays cleanable)."""
    name = head[0].rsplit("/", 1)[-1]
    if name == "git" and _args(head)[:1] == ["clean"]:
        taken = _values(head)
        first = _first_operand(head)
        named = any(
            i not in taken and not w.startswith("-") for i, w in enumerate(head) if i >= first
        )
        return head if named or not _log_part(cwd) else [*head, "."]
    if name != "find":
        return head
    i = 1
    while i < len(head) and head[i] in {"-H", "-L", "-P"}:
        i += 1
    if i < len(head) and not head[i].startswith(("-", "(", "!")):
        return head
    return [*head[:i], ".", *head[i:]]


def _operand(name: str, word: str, cwd: str) -> str:
    """The path operand `word` resolved; a `git clean` of scratch keeps its own spelling."""
    full = _resolved(word, cwd)
    return word if name == "git" and not _log_part(full) else full


def _anchored(head: list[str], cwd: str) -> list[str]:
    """`head` with each relative path operand that lands inside `.ddflow` from `cwd` spelt in
    full (B9eba9b5c33). A word that names `.ddflow` itself is judged as written. A `find`
    with no start path gets the `.` it starts at."""
    head = _with_start(head, cwd)
    first = _first_operand(head)
    name = head[0].rsplit("/", 1)[-1]
    taken = _values(head)
    end = head.index("--") if "--" in head else len(head)  # after it, every word is an operand
    return [
        w
        if i < first or w.startswith(("/", "~")) or reaches(w) or i in taken
        else _attached(name, w, cwd)
        if i <= end and w.startswith("-")
        else _operand(name, w, cwd)
        for i, w in enumerate(head)
    ]


def refusal(words: list[str], lifted: set[str], places: tuple[str, ...] = ()) -> Refusal | None:
    """The data-loss refusal for a command that destroys the event log by its path, or None.
    `places` are the directories the shell may stand in when it runs."""
    head = _head(words)
    if not head or LIFT in lifted:
        return None
    for read in (head, *(_anchored(head, p) for p in places)):
        taken = _values(read)
        name = read[0].rsplit("/", 1)[-1]
        entry = _entry(
            [w for i, w in enumerate(read) if i not in taken and not _value_in_word(name, w)]
        )
        if entry and entry not in lifted:
            return Refusal(entry, " ".join(words)[:200], _INSTEAD, True, path_guard=True)
    return None
