"""An agent's own change of agent settings, refused by the pre-tool hook (Ba1311e7ec3).

"User consent is needed if the agent by itself wants to modify the settings, not ddflow" (operator
decision D76f85e03b4). So any change by an edit tool or a shell command is refused, whatever it
would leave, and the refusal names the command that asks the operator. ddflow's own commands write
from their own process and never reach this; a person's editor does not either. A lane's copy in
its own worktree is not in force until it is merged, and is left to the lease and the merge.

What it cannot read is said in `forbidden_writes`. Ports and adapters: a service; no new port.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from itertools import islice
from pathlib import Path
from typing import Any

from ..adapters import fsio
from ..adapters.platform import Posix
from . import agent_settings as AS
from . import forbidden_writes as FW
from .forbidden_discard import Refusal, _head

#: The lift name.
LIFT = "agent-settings"
INSTEAD = (
    "write what the file should hold to another file and ask the operator with `ddflow "
    "agent-settings FILE --from NEWFILE --approval request` (without a shell: ask them to run it "
    "themselves, without --approval, which is their consent); ddflow's own hooks and servers are "
    "put right by `ddflow adopt` or `ddflow hooks install`, which need no approval"
)
HOST = Posix()
#: The most files one pattern among a copy's sources is followed to: the hook answers at once.
SEEN = 1000
_HOMES = ("~/", "$HOME/", "${HOME}/")


def _path(target: str, place: str) -> Path:
    for spelt in _HOMES:
        if target.startswith(spelt):
            return HOST.home_dir() / target[len(spelt) :]
    here = f"/{place}/"
    for spelt in _HOMES:  # `cd ~/x` before: the place is kept as it was spelt
        if (at := here.rfind(f"/{spelt}")) >= 0 and not _is_there(Path(place)):
            return HOST.home_dir() / here[at + 1 + len(spelt) :].strip("/") / target
    return Path(place) / target


def _is_there(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:  # it lies where this user may not look, so its content cannot be copied either
        return False


def _is_pattern(path: Path) -> bool:
    return any(c in str(path) for c in "*?[")


def _named(path: Path, those: Iterable[Path]) -> bool:
    """Whether ``path`` is a shell pattern that names one of ``those`` that is there. As the shell
    has it, a pattern takes a name with a leading dot only when it is spelt with one."""
    if not _is_pattern(path):
        return False
    spelt = AS.absolute(path).parts
    return any(
        len(at.parts) == len(spelt) and all(map(_takes, spelt, at.parts))
        for at in those
        if _is_there(at)
    )


def _takes(pattern: str, name: str) -> bool:
    dotted = name.startswith(".") and not pattern.startswith(".")
    return pattern == name or (fnmatchcase(name, pattern) and not dotted)


def _holds(path: Path, known: AS.Guarded) -> bool:
    """Whether ``path`` is a directory settings lie in, or a shell pattern naming one."""
    spelt, every = AS.absolute(path), (*known.files, *known.dirs)
    if _named(path, [q for at in every for q in (at, *at.parents)]):
        return True
    there = [at for at in every if _is_there(at)]
    return any(spelt in at.parents or path.resolve() in at.resolve().parents for at in there)


def _followed(pattern: Path) -> Iterator[Path]:
    """The files a shell pattern stands for."""
    # `**` is `*` to a shell unless it was told otherwise; a walk of the disk is not for a hook
    parts = [re.sub(r"\*+", "*", part) for part in pattern.parts]
    every = Path(parts[0]).glob("/".join(parts[1:]))
    return (p for p in every if all(map(_takes, parts, p.parts)))


@dataclass
class _Source:
    """One operand of a copy, as it lies on disk."""

    found: list[Path]
    #: There is more of it than a hook looks into.
    more: bool = False


def _sources(words: list[str], place: str) -> list[_Source]:
    """The operands of a copy, a pattern followed. After `--` every word is one."""
    args = _head(words)[1:]
    end = args.index("--") if "--" in args else len(args)
    out = []
    for word in (*(w for w in args[:end] if not w.startswith("-")), *args[end + 1 :]):
        path = _path(word, place)
        if not _is_pattern(path):
            out.append(_Source([path] if _is_there(path) else []))
            continue
        found = list(islice(_followed(AS.absolute(path)), SEEN + 1))
        out.append(_Source([p for p in found[:SEEN] if _is_there(p)], len(found) > SEEN))
    return out


def _brings(path: Path, sources: list[_Source], known: AS.Guarded) -> bool:
    """Whether a directory the command copies or moves to ``path`` holds, on disk, what would be a
    settings file there, one that need not be there yet; or may, with too many to look into."""
    spelt = AS.absolute(path)
    below = [at.relative_to(spelt) for at in (*known.files, *known.dirs) if spelt in at.parents]
    if below and any(source.more for source in sources):
        return True
    every = [src for source in sources for src in source.found if AS.absolute(src) != spelt]
    return any(_is_there(src / rel) for src in every for rel in below)


def refusal(
    words: list[str], root: Path | None, places: tuple[str, ...], lifted: set[str]
) -> Refusal | None:
    """The refusal of a shell command that writes agent settings. ``places`` are the directories
    the shell may stand in."""
    if LIFT in lifted:
        return None
    known = AS.guarded(root and Path(root), HOST.home_dir())
    brought = {p: _sources(words, p) for p in places} if FW.copies(words) else {}
    # a source that cannot be seen (another host's, one made on this same line) may hold anything
    unseen = any(not source.found for each in brought.values() for source in each[:-1])
    names = tuple(dict.fromkeys(at.name for at in known.files)) if unseen else ()
    written, whole = FW.targets(words, names)
    for target, place in itertools.product(dict.fromkeys([*written, *whole]), places):
        path = _path(target, place)
        if AS.which(path, known) is not None or _named(path, known.files):
            what = "a file with agent settings"
        elif target in whole and _holds(path, known):
            what = "which holds agent settings"
        elif place in brought and _brings(path, brought[place], known):
            what = "and brings agent settings with it"
        else:
            continue
        because = f"it writes {target}, {what}, and an agent changes those only with consent"
        return Refusal(f"write {target}", " ".join(words)[:200], INSTEAD, True, because=because)
    return None


def tool_problem(root: Path, args: Mapping[str, Any], paths: list[str], cwd: Path) -> str:
    """Why an edit tool's call may not write ``paths``, or ""."""
    if not paths:
        return ""
    known = AS.guarded(Path(root), HOST.home_dir())
    for raw in paths:
        path = _path(raw, str(cwd))
        if AS.which(path, known) is None or _unchanged(path, args):
            continue
        return (
            f"ddflow settings guard: {raw} holds agent settings, and an agent changes those only "
            f"with the operator's consent. Instead: {INSTEAD}."
        )
    return ""


def _unchanged(path: Path, args: Mapping[str, Any]) -> bool:
    try:
        return FW.result(path, args) == fsio.read_text(path, encoding="utf-8")
    except (OSError, ValueError):  # not there yet, or not text: the call changes it
        return False
