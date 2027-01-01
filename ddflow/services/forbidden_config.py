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
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..config import Config
from . import forbidden_settings as FS
from . import forbidden_writes as FW
from .approvals import config_record as CR
from .forbidden_discard import Refusal
from .guard_runs import Attempt

#: The lift name.
LIFT = "ddflow-config"
#: What a copy of a directory's contents may replace, seen from `.ddflow/local/`, `.ddflow/` or the
#: project: each guarded file by its name, below `.ddflow`, and whole.
_CONTENTS = tuple(
    dict.fromkeys(
        spelling
        for path in CR.files(Path())
        for spelling in (path.name, str(path.relative_to(".ddflow")), str(path))
    )
)
INSTEAD = (
    "change one setting with `ddflow config KEY VALUE` (add --local for this machine); one only a "
    "person may loosen asks for them with `--approval request`"
)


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
    own = None if root is None or LIFT in lifted else _own(words, Path(root), places)
    return own or FS.refusal(words, root, places, lifted)


def _own(words: list[str], root: Path, places: tuple[str, ...]) -> Refusal | None:
    written, whole = FW.targets(words, _CONTENTS)
    for target, place in itertools.product(dict.fromkeys([*written, *whole]), places):
        path = Path(place) / target
        if _in_force(path, root) is not None:
            what = "a config file in force"
        elif target in whole and _holds(path, root):
            what = "which holds config files in force"
        else:
            continue
        because = f"it writes {target}, {what}, past the config guard"
        return Refusal(f"write {target}", " ".join(words)[:200], INSTEAD, True, because=because)
    return None


def tool_problem(root: Path, args: Mapping[str, Any], paths: list[str], cwd: Path) -> str:
    """Why an edit tool's call may not write ``paths``, or ""."""
    root = Path(root)
    for raw in paths:
        target = _in_force(Path(cwd) / raw, root)
        if target is None:
            continue
        text = FW.result(target, args) if target != CR.path_of(root) else None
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
    return FS.tool_problem(root, args, paths, cwd)


class WrongForm(ValueError):
    """A `[hooks]` command list is not a list of words. The rest of the config is read, so only
    that list is the built-in one: the lease and config checks go on."""


def load_config(repo: Path) -> tuple[Config, Exception | None]:
    """The project's config for the command guard, and why some of it is the built-in one: a
    config that cannot be read, or a list in the wrong form (a table loads, with no entry or
    with its keys as entries), must not switch the guard off."""
    with Attempt() as read:
        cfg = Config.load(repo)
    if read.error is not None:
        cfg = Config()
        cfg.root = Path(repo)
        return cfg, read.error
    wrong = []
    for name in ("forbidden_commands", "allowed_commands"):
        words = getattr(cfg.hooks, name)
        if not (isinstance(words, list) and all(isinstance(w, str) for w in words)):
            setattr(cfg.hooks, name, getattr(Config().hooks, name))
            wrong.append(name)
    if not wrong:
        return cfg, None
    return cfg, WrongForm(f"[hooks] {' and '.join(wrong)}: no list of words")


def built_in_note(why: Exception) -> str:
    """What a refusal by the built-in list adds, so nobody looks for the entry in the config."""
    if isinstance(why, WrongForm):
        return f" (The built-in list stands in for a setting in the wrong form: {why})"
    return f" (The project's config cannot be read, so the built-in list applies: {type(why).__name__}: {why})"
