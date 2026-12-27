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
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from ..adapters import fsio
from ..adapters.platform import Posix
from . import agent_settings as AS
from . import forbidden_writes as FW
from .forbidden_discard import Refusal

#: The lift name.
LIFT = "agent-settings"
INSTEAD = (
    "write what the file should hold to another file and ask the operator with `ddflow "
    "agent-settings FILE --from NEWFILE --approval request` (without a shell: ask them to run it "
    "themselves, without --approval, which is their consent); ddflow's own hooks and servers are "
    "put right by `ddflow adopt` or `ddflow hooks install`, which need no approval"
)
HOST = Posix()
_HOMES = ("~/", "$HOME/", "${HOME}/")


def _path(target: str, place: str) -> Path:
    for spelt in _HOMES:
        if target.startswith(spelt):
            return HOST.home_dir() / target[len(spelt) :]
    return Path(place) / target


def _named(path: Path, those: Iterable[Path]) -> bool:
    """Whether ``path`` is a shell pattern that names one of ``those`` that is there. As the shell
    has it, a pattern takes a name with a leading dot only when it is spelt with one."""
    if not any(c in str(path) for c in "*?["):
        return False
    spelt = AS.absolute(path)
    return any(
        at.match(str(spelt)) and (spelt.name.startswith(".") or not at.name.startswith("."))
        for at in those
        if at.exists()
    )


def _holds(path: Path, known: AS.Guarded) -> bool:
    """Whether ``path`` is a directory settings lie in, or a shell pattern naming one."""
    spelt, every = AS.absolute(path), (*known.files, *known.dirs)
    if _named(path, [q for at in every for q in (at, *at.parents)]):
        return True
    there = [at for at in every if at.exists()]
    return any(spelt in at.parents or path.resolve() in at.resolve().parents for at in there)


def _brings(path: Path, words: list[str], place: str, known: AS.Guarded) -> bool:
    """Whether a directory the command copies or moves to ``path`` holds, on disk, what would be a
    settings file there, one that need not be there yet."""
    spelt = AS.absolute(path)
    below = [at.relative_to(spelt) for at in (*known.files, *known.dirs) if spelt in at.parents]
    sources = [_path(w, place) for w in words if not w.startswith("-")]
    return any((src / rel).exists() for src in sources if src != path for rel in below)


def refusal(
    words: list[str], root: Path | None, places: tuple[str, ...], lifted: set[str]
) -> Refusal | None:
    """The refusal of a shell command that writes agent settings. ``places`` are the directories
    the shell may stand in."""
    if LIFT in lifted:
        return None
    known = AS.guarded(root and Path(root), HOST.home_dir())
    names = tuple(dict.fromkeys(at.name for at in known.files))
    written, whole = FW.targets(words, names)
    copies = FW.copies(words)
    for target, place in itertools.product(dict.fromkeys([*written, *whole]), places):
        path = _path(target, place)
        if AS.which(path, known) is not None or _named(path, known.files):
            what = "a file with agent settings"
        elif target in whole and _holds(path, known):
            what = "which holds agent settings"
        elif copies and _brings(path, words, place, known):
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
