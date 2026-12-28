"""What a shell command or an edit tool's call would write, read off its words or arguments.

Shared by the guards of files an agent may not write by itself: `forbidden_config` (ddflow's own
config) and `forbidden_settings` (agent settings). It reads; it never judges.

Not read: an interpreter's own file calls (`python -c`), a path held in a variable, what an archive
holds (`tar -x`, `unzip`).
Ports and adapters: a service; files are read through `adapters.fsio`, and no new port.
"""

from __future__ import annotations

import itertools
import posixpath
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..adapters import fsio
from .forbidden_discard import _head

_REDIRECTS = re.compile(r"(?:>>?|>\||&>>?|>&)")
_WRITERS = frozenset({"tee", "rm", "unlink", "shred", "truncate"})
_COPIERS = frozenset({"cp", "mv", "install", "ln", "rsync"})
_IN_PLACE = re.compile(r"-[A-Za-z]*i.*|--in-place.*")
#: `-t DIR`, `-tDIR`, `-ft DIR`, `--target-directory DIR`, `--target-directory=DIR` (and a prefix).
_INTO = re.compile(r"-[A-Za-su-z]*t(.*)|--t[a-z-]*(?:=(.*))?")
#: `-T` anywhere in a group (`-rT`, `-Tr`; behind `t` or `S` it is their value) and
#: `--no-target-directory` (or a prefix): the destination is the copy itself, not where it goes.
_ITSELF = re.compile(r"-[A-RU-Za-su-z]*T.*|--no-t[a-z-]*")
_EDITORS = frozenset({"sed", "gsed", "perl", "ruby"})
#: The names an edit tool gives its arguments, across harnesses.
_CONTENT = ("content", "contents", "file_text")
_OLD = ("old_string", "oldString", "old_str")
_NEW = ("new_string", "newString", "new_str")


def targets(words: list[str], contents: tuple[str, ...] = ()) -> tuple[list[str], list[str]]:
    """(the paths the command writes: a redirection's, or its operands for a command that writes
    them; those of them it removes or replaces with all they hold). ``contents``: the guarded
    names a copy of a whole directory may bring."""
    found = [b for a, b in itertools.pairwise(words) if _REDIRECTS.fullmatch(a)]
    head = list(itertools.takewhile(lambda w: not _REDIRECTS.fullmatch(w), _head(words)))
    if not head:
        return found, []
    name, args = head[0].rsplit("/", 1)[-1], head[1:]
    operands = [a for a in args if not a.startswith("-")]
    in_place = name in _EDITORS and any(_IN_PLACE.fullmatch(a) for a in args)
    if name in _WRITERS or in_place:
        return found + operands, operands if name == "rm" else []
    if name in _COPIERS:
        written, whole = _copied(name, args, operands, contents)
        return found + written, whole
    return found + [a[3:] for a in args if name == "dd" and a.startswith("of=")], []


def copies(words: list[str]) -> bool:
    """Whether the command copies or moves what it is given to a place it names."""
    head = _head(words)
    return bool(head) and head[0].rsplit("/", 1)[-1] in _COPIERS


def _into(args: list[str]) -> list[str]:
    """The directories `-t DIR` names, in any of its spellings."""
    found = ((i, _INTO.fullmatch(a)) for i, a in enumerate(args))
    return [got[1] or got[2] or "".join(args[i + 1 : i + 2]) for i, got in found if got]


def _copied(
    name: str, args: list[str], operands: list[str], inside: tuple[str, ...]
) -> tuple[list[str], list[str]]:
    """What a copy writes: its destination and, where that is a directory, the file it gets there;
    for `mv` also the source, which is gone afterwards. Then those a directory copied under the
    same name replaces: all but a destination that only receives it. `-t DIR` names the directory
    first, in any of its spellings; every other operand is then a source."""
    into = [] if name == "rsync" else _into(args)  # rsync's `-t` keeps times
    sources = [o for o in operands if o not in into] if into else operands[:-1]
    into = into or operands[-1:]
    named = [src for src in sources if not (name == "rsync" and src.endswith("/"))]
    there = [f"{d}/{posixpath.basename(src.rstrip('/'))}" for d in into for src in named]
    # `DIR/.`, and rsync's `DIR/`, copy what is in the directory, a config file included
    contents = ("/", "/.") if name == "rsync" else ("/.",)
    if any(src.endswith(contents) for src in sources):
        there += [f"{d}/{name}" for d in into for name in inside]
    gone = sources if name == "mv" else []
    itself = name != "rsync" and any(_ITSELF.fullmatch(a) for a in args)
    return [*gone, *into, *there], [*gone, *there, *(into if itself else [])]


def _first(args: Mapping[str, Any], names: tuple[str, ...]) -> str | None:
    return next((args[n] for n in names if isinstance(args.get(n), str)), None)


def result(path: Path, args: Mapping[str, Any]) -> str | None:
    """The text the edit tool would leave in ``path``, or None when its arguments do not say."""
    if (whole := _first(args, _CONTENT)) is not None:
        return whole
    many = args.get("edits")
    edits = many if isinstance(many, list) else [args]
    try:
        text = fsio.read_text(path, encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except (OSError, ValueError):  # not to be read, or not text: what is left cannot be told
        return None
    for edit in edits:
        old, new = (
            (_first(edit, _OLD), _first(edit, _NEW)) if isinstance(edit, dict) else (None,) * 2
        )
        if old is None or new is None:
            return None
        everywhere = edit.get("replace_all") or edit.get("replaceAll")
        text = text.replace(old, new) if everywhere else text.replace(old, new, 1)
    return text
