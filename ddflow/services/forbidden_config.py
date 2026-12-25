"""An agent's direct edit of the config files in force, refused by the pre-tool hook (B710499fb50).

`ddflow config` judges each write and takes an approval; a write of the file itself skipped both. A
shell command that writes one of the files is refused as it stands, because its result cannot be
told. An edit tool's call is judged by its result, exactly as `ddflow config` would judge it, so an
edit that loosens nothing goes through.

Only THIS project's files in force count: the primary checkout's committed and machine-local ones.
A lane's own copy takes effect when it is merged, and another project's files are not this guard's.
Ports and adapters: a service; files are read through `adapters.fsio`, the judgement is
`approvals.config_guard`'s by way of `config_record`, and no new port is introduced.

Not read: an interpreter's own file calls (`python -c`), a path held in a variable, what an archive
holds (`tar -x`, `unzip`). What gets past
is named by doctor and the brief (`approvals.config_record`).
"""

from __future__ import annotations

import itertools
import posixpath
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..adapters import fsio
from .approvals import config_record as CR
from .forbidden_discard import Refusal, _head

#: The lift name.
LIFT = "ddflow-config"
_REDIRECTS = re.compile(r"(?:>>?|>\||&>>?|>&)")
_WRITERS = frozenset({"tee", "rm", "unlink", "shred", "truncate"})
_COPIERS = frozenset({"cp", "mv", "install", "ln", "rsync"})
_IN_PLACE = re.compile(r"-[A-Za-z]*i.*|--in-place.*")
#: What a copy of a directory's contents may replace, seen from `.ddflow/local/`, `.ddflow/` or the
#: project: each guarded file by its name, below `.ddflow`, and whole.
_CONTENTS = tuple(
    dict.fromkeys(
        spelling
        for path in CR.files(Path())
        for spelling in (path.name, str(path.relative_to(".ddflow")), str(path))
    )
)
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

INSTEAD = (
    "change one setting with `ddflow config KEY VALUE` (add --local for this machine); one only a "
    "person may loosen asks for them with `--approval request`"
)


def _targets(words: list[str]) -> tuple[list[str], list[str]]:
    """(the paths the command writes: a redirection's, or its operands for a command that writes
    them; those of them it removes or replaces with all they hold)."""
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
        written, whole = _copied(name, args, operands)
        return found + written, whole
    return found + [a[3:] for a in args if name == "dd" and a.startswith("of=")], []


def _into(args: list[str]) -> list[str]:
    """The directories `-t DIR` names, in any of its spellings."""
    found = ((i, _INTO.fullmatch(a)) for i, a in enumerate(args))
    return [got[1] or got[2] or "".join(args[i + 1 : i + 2]) for i, got in found if got]


def _copied(name: str, args: list[str], operands: list[str]) -> tuple[list[str], list[str]]:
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
        there += [f"{d}/{name}" for d in into for name in _CONTENTS]
    gone = sources if name == "mv" else []
    itself = name != "rsync" and any(_ITSELF.fullmatch(a) for a in args)
    return [*gone, *into, *there], [*gone, *there, *(into if itself else [])]


def _in_force(path: Path, root: Path) -> Path | None:
    """The guarded file ``path`` is, under any name: spelt another way, a symlink to it, or a hard
    link (one file on disk). None when it is none of them."""
    for guarded in (*CR.files(root), CR.path_of(root)):
        try:
            if path.resolve() == guarded.resolve() or path.samefile(guarded):
                return guarded
        except OSError:  # one of them is not there: no other name of the same file
            continue
    return None


def _holds(path: Path, root: Path) -> bool:
    """Whether ``path`` is a directory a guarded file lies in, or a shell pattern naming one or the
    file. Read both as it is spelt and through symlinks: removing a link to the project removes the
    link alone, removing what `.ddflow/local` links to removes the files."""
    spelt = path.resolve() if path.name in ("", "..") else path.parent.resolve() / path.name
    for guarded in (*CR.files(root), CR.path_of(root)):
        lexical = Path(root).resolve() / guarded.relative_to(root)
        if spelt in {*lexical.parents, *guarded.resolve().parents}:
            return True
        if any(c in str(path) for c in "*?[") and any(
            at.match(str(spelt)) and (spelt.name.startswith(".") or not at.name.startswith("."))
            for at in (lexical, *lexical.parents)
        ):
            return True
    return False


def refusal(
    words: list[str], root: Path | None, places: tuple[str, ...], lifted: set[str]
) -> Refusal | None:
    """The refusal of a shell command that writes a config file in force. ``places`` are the
    directories the shell may stand in."""
    if root is None or LIFT in lifted:
        return None
    written, whole = _targets(words)
    for target, place in itertools.product(dict.fromkeys([*written, *whole]), places):
        path = Path(place) / target
        if _in_force(path, Path(root)) is not None:
            what = "a config file in force"
        elif target in whole and _holds(path, Path(root)):
            what = "which holds config files in force"
        else:
            continue
        because = f"it writes {target}, {what}, past the config guard"
        return Refusal(f"write {target}", " ".join(words)[:200], INSTEAD, True, because=because)
    return None


def _first(args: Mapping[str, Any], names: tuple[str, ...]) -> str | None:
    return next((args[n] for n in names if isinstance(args.get(n), str)), None)


def _result(path: Path, args: Mapping[str, Any]) -> str | None:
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


def tool_problem(root: Path, args: Mapping[str, Any], paths: list[str], cwd: Path) -> str:
    """Why an edit tool's call may not write ``paths``, or ""."""
    root = Path(root)
    for raw in paths:
        target = _in_force(Path(cwd) / raw, root)
        if target is None:
            continue
        text = _result(target, args) if target != CR.path_of(root) else None
        now = CR.state(root, {target: text}) if text is not None else None
        if now is None:
            return (
                f"ddflow config guard: {raw} is in force, and what this edit would leave in it "
                f"cannot be judged. Instead: {INSTEAD}."
            )
        if loose := CR.loosened(CR.state(root) or {}, now):
            return (
                f"ddflow config guard: this edit of {raw} changes {', '.join(loose)}, which only a "
                f"person may loosen. Instead: {INSTEAD}."
            )
    return ""
