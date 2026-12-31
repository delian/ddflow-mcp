"""The packaged layer: `templates/default.d/` (or the single `default.toml`), read under every other layer (CE-defaults-file).

The files are generated from the section declarations and pinned to them, so they normally say
what the dataclass defaults already say. Each knob is therefore COMPARED and only a value that
differs goes through `Config._apply_knob`: coercing all of them costs more than the parse, on
every load, for nothing (R555dc3c874). A differing value keeps the source name "default",
because that is what the layer is to everything that asks whether anyone set a knob.

They are parsed once per process (`Config.load` runs several times per command). Until
CE-defaults-source moves the values here the dataclasses are a complete fallback, so a file
that can not be read, or a value no knob can take, warns and is passed over: refusing would
also stop `ddflow pins regenerate`, the command that repairs it. A readable value that merely
differs is applied, because a layer wins over what is under it, and warned about, because
until then any difference is drift.
"""

from __future__ import annotations

import copy
import functools
import sys
from dataclasses import fields
from pathlib import Path
from typing import Any

from ..adapters.toml import TomlLibIo
from ..config_sections._layers import (
    PACKAGED_DEFAULTS,
    PACKAGED_DIR,
    ConfigConflict,
    dropin_files,
    has_conflict_markers,
    read_dropin_dir,
    read_toml,
)

_REPAIR = "repair it with `ddflow pins regenerate --only default-toml`"
_BUILT_IN = "the built-in defaults apply"

#: Knobs a drift warning names; the rest it counts.
DRIFT_SHOWN = 5

#: What this process has already said: `Config.load` runs several times per command.
_SAID: set[str] = set()


def _say(problem: str) -> None:
    """``problem`` on stderr, once per process, so `--json` and MCP replies stay parseable."""
    if problem not in _SAID:
        _SAID.add(problem)
        print(f"ddflow: warning: {problem}; {_REPAIR}", file=sys.stderr)


def _where() -> Path:
    """The layout that is read, for a message: the folder when it holds files, else the single file."""
    try:
        return PACKAGED_DIR if dropin_files(PACKAGED_DIR) else PACKAGED_DEFAULTS
    except OSError:
        return PACKAGED_DIR


def _say_drift(keys: list[str]) -> None:
    more = len(keys) - DRIFT_SHOWN
    named = ", ".join(keys[:DRIFT_SHOWN]) + (f" and {more} more" if more > 0 else "")
    _say(f"the packaged {_where()} is stale at {named}")


def _read_joined(found: list[Path]) -> dict[str, Any]:
    """The tables of ``found`` parsed as ONE text: every command loads them, and a parser started once
    per file took twice as long. `{}` when that would not surely read as file by file (a file that does
    not begin with a table or whose table is not in the result, conflict markers, a table in two files,
    bad TOML): `read_dropin_dir` then reads them one at a time and names the file at fault."""
    texts = [p.read_text(encoding="utf-8").lstrip() for p in found]
    tables = []
    for text in texts:
        first = next((ln for ln in text.splitlines() if ln and not ln.startswith("#")), "").strip()
        if not (first.startswith("[") and first.endswith("]")):
            return {}
        tables.append(first.strip("[]").split("."))
    whole = "\n".join(texts)
    if has_conflict_markers(whole):
        return {}
    try:
        read = TomlLibIo().loads(whole)
    except ValueError:
        return {}
    return read if all(_holds(read, path) for path in tables) else {}


def _holds(read: dict[str, Any], path: list[str]) -> bool:
    """Whether the table ``path`` is there: a string left open in one file would swallow the next."""
    at: Any = read
    for name in path:
        at = at.get(name) if isinstance(at, dict) else None
    return isinstance(at, dict)


@functools.cache
def packaged() -> dict[str, Any]:
    """The parsed packaged defaults, or `{}` (having warned) when they can not be read: the
    `default.d` drop-in directory when it holds files, else the single `default.toml`."""
    source = PACKAGED_DIR  # what a failure names, from the probe on
    try:  # the probe is inside the try: an unreadable directory must warn, not crash
        if found := dropin_files(PACKAGED_DIR):
            return _read_joined(found) or read_dropin_dir(PACKAGED_DIR)
        source = PACKAGED_DEFAULTS
        return read_toml(source)
    except (OSError, ValueError, ConfigConflict) as exc:  # ValueError: bad UTF-8 or TOML
        _say(f"cannot read the packaged {source}: {exc}; {_BUILT_IN}")
        return {}


def _differs(have: Any, raw: Any) -> bool:
    """Does the packaged ``raw`` differ from the declared ``have``? Python says `False == 0`;
    TOML does not, so a bool against a non-bool is a difference (and then a bad value)."""
    return have != raw or isinstance(have, bool) is not isinstance(raw, bool)


def _lay_section(cfg: Any, sec: str, table: dict[str, Any], drift: list[str]) -> None:
    """Lay one `[sec]` table under ``cfg``, adding to ``drift`` each key that is not the
    declaration's. Only a declared field is a knob: every object has a `__class__`."""
    target = getattr(cfg, sec)
    known = {f.name for f in fields(target)}
    for knob, raw in table.items():
        if knob not in known:
            drift.append(f"{sec}.{knob}")
        elif _differs(getattr(target, knob), raw):
            have = getattr(target, knob)
            if isinstance(have, bool) is not isinstance(raw, bool):
                want = "a boolean" if isinstance(have, bool) else f"a {type(have).__name__}"
                bad = f"the packaged {_where()} holds a bad {sec}.{knob}: not {want}"
                _say(f"{bad}; {_BUILT_IN}")
                continue
            try:  # a copy: the parse is shared by every load in this process
                cfg._apply_knob(sec, knob, copy.deepcopy(raw), "default", False)
                drift.append(f"{sec}.{knob}")
            except (ValueError, TypeError) as exc:
                bad = f"the packaged {_where()} holds a bad {sec}.{knob}: {exc}"
                _say(f"{bad}; {_BUILT_IN}")


def apply_packaged(cfg: Any) -> None:
    """Lay the packaged file under ``cfg``, a `Config` holding only its dataclass defaults.

    A key the declarations lack is drift, said on stderr and never put in `unknown_knobs`:
    that list blames the project's own config. `_FOREIGN_TABLES` such as `[gate.*]` are not
    sections, so their readers stay in charge.
    """
    sections = set(cfg._sections())
    drift: list[str] = []
    for sec, table in packaged().items():
        if sec in cfg._FOREIGN_TABLES:
            continue
        if sec not in sections:
            drift.append(f"[{sec}]")
        elif isinstance(table, dict):
            _lay_section(cfg, sec, table, drift)
        else:
            _say(f"the packaged {_where()} holds a bad [{sec}]: not a table; {_BUILT_IN}")
    if drift:
        _say_drift(drift)
