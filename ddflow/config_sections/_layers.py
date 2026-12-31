"""Where each config layer lives: the one definition.

The loader (`Config.load`), every overlay reader (`tomlcfg.config_paths`) and every writer
(`services/configwrite`) ask `layer_path`, so a layer cannot be in one place for the reader
and another for the writer (bug B-reviewers-write-committed). It sits in `config_sections`
because `config` imports nothing else and every layer above it reads the layers.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..adapters.toml import TomlLibIo

#: The git-ignored machine-local directory (decision D-no-own-services-local-dir).
LOCAL_DIR = Path(".ddflow") / "local"

#: The two config layers, in precedence order (later wins): the committed `.ddflow/` files
#: ("file", the name `Config.sources` gives it) and the git-ignored `.ddflow/local/` ones.
LAYERS = ("file", "local")

#: The packaged defaults, the lowest layer (D-config-layer-order): shipped with the code, so
#: no writer targets it and it is not in `LAYERS`. The single file is read only where there is no
#: `PACKAGED_DIR`.
PACKAGED_DEFAULTS = Path(__file__).resolve().parent.parent / "templates" / "default.toml"

#: The packaged defaults as they ship: one file per section and per default gate, so that a new setting
#: touches its own section's file only. `views/default_toml.py` generates them.
PACKAGED_DIR = Path(__file__).resolve().parent.parent / "templates" / "default.d"


def layer_path(root: Path, layer: str = "file", own: str = "config.toml") -> Path:
    """The file ``layer`` keeps ``own`` in: `<root>/.ddflow/<own>` for the committed layer,
    `<root>/.ddflow/local/<own>` for the machine-local one. Raises `ValueError` for another
    layer name."""
    if layer not in LAYERS:
        raise ValueError(f"unknown config layer {layer!r}; one of {', '.join(LAYERS)}")
    return Path(root) / (LOCAL_DIR if layer == "local" else Path(".ddflow")) / own


class ConfigConflict(Exception):
    """A config layer file holds git merge-conflict markers (B6b8d1f7a0f): refused (exit 3)
    with the file named, where it used to die as a raw `TOMLDecodeError`."""

    exit_code = 3  # REFUSED (`core.outcome.exit_for`)

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        parts = self.path.parts
        ddflow = len(parts) - 1 - parts[::-1].index(".ddflow") if ".ddflow" in parts else -1
        rel = "/".join(parts[ddflow:]) if ddflow >= 0 else str(path)
        super().__init__(f"resolve the merge conflict in {rel} (git status)")


#: Set by the CLI for the commands that still run over a conflicted layer (`doctor`, `help`):
#: such a file then reads as empty instead of refusing, and `doctor` reports it itself.
_tolerate: ContextVar[bool] = ContextVar("ddflow_tolerate_config_conflict", default=False)


@contextlib.contextmanager
def tolerating_conflicts(on: bool = True) -> Iterator[None]:
    """Within the block, `read_toml` reads a conflict-marked file as empty (when ``on``)."""
    token = _tolerate.set(on or _tolerate.get())
    try:
        yield
    finally:
        _tolerate.reset(token)


#: Layer files read as if they already held another text (`pending_text`), by resolved path.
_pending: ContextVar[Mapping[Path, str]] = ContextVar(
    "ddflow_pending_config_text", default=MappingProxyType({})
)


@contextlib.contextmanager
def pending_text(path: Path, text: str) -> Iterator[None]:
    """Within the block, `read_toml` and `layer_exists` answer as if ``path`` held ``text``.

    How a write is JUDGED before it is made: a guard that reads the layers from disk (which
    reviewers are in force) sees the result without the file ever holding it, so a refused
    write leaves no trace and an approval is not spent on one (B542ea15064)."""
    token = _pending.set({**_pending.get(), Path(path).resolve(): text})
    try:
        yield
    finally:
        _pending.reset(token)


def layer_exists(path: Path) -> bool:
    """Whether the layer file ``path`` is there to read: on disk, or pending (`pending_text`)."""
    # Nothing pending is every ordinary load: no path is resolved for it.
    pending = _pending.get()
    return (bool(pending) and Path(path).resolve() in pending) or Path(path).is_file()


def _layer_text(path: Path) -> str:
    pending = _pending.get()
    text = pending.get(Path(path).resolve()) if pending else None
    return Path(path).read_text(encoding="utf-8") if text is None else text


_OURS = re.compile(r"^<<<<<<< ", re.MULTILINE)
_SEP = re.compile(r"^=======\r?$", re.MULTILINE)
_THEIRS = re.compile(r"^>>>>>>> ", re.MULTILINE)


def has_conflict_markers(text: str) -> bool:
    """Whether ``text`` holds a git conflict: the opening, separator and closing lines all
    present (one marker-like line alone, e.g. quoted in prose, is not a conflict)."""
    return bool(_OURS.search(text) and _SEP.search(text) and _THEIRS.search(text))


def read_toml(path: Path) -> dict[str, Any]:
    """The TOML table in ``path``. Raises `ConfigConflict` when it holds merge-conflict
    markers (even where they sit inside a string and the text still parses), else whatever
    `TomlIo.loads` raises for a file that is merely malformed."""
    text = _layer_text(path)
    if has_conflict_markers(text):
        if _tolerate.get():
            return {}
        raise ConfigConflict(path)
    return TomlLibIo().loads(text)


def _opens_multiline(value: str) -> str | None:
    """The triple quote ``value`` opens a multi-line string with (and does not close on the same
    line), else None."""
    dq = '"""'
    sq = "\x27\x27\x27"
    q = dq if dq in value else sq
    return q if value.count(q) == 1 else None


def _array_depth(previous: int, value: str) -> int:
    """Multi-line array brace depth after a `knob = [ ...` value line."""
    return previous + value.count("[") - value.count("]")


def read_toml_lines(path: Path) -> dict[str, int]:
    """Per-key origin: the line each key's winning value sits on, keyed by the dotted key.

    ``config show --origin`` prints ``file:line`` per key, so a key reads as its OWN source
    line, not its section's header. Built by a line scan, never `tomlkit` (the load path
    must not import it), over the file's structure the way TOML reads it:

    * ``[section]`` / ``[a.b]`` / ``[table!]`` / ``[[table]]`` start a table -- they record
      the table path at its line (the ``!`` REPLACE and the ``[[` array markers are dropped);
    * ``knob = value`` under a table records ``section.knob`` at its line; a dotted key under
      a table records ``section.a.b``; a top-level dotted key records ``a.b``;
    * a triple-quoted multi-line string's body, and a multi-line array's continuation lines
      (which begin with ``[`` or ``,`` or ``]`` but are VALUES), never record a key.

    A file that does not parse returns `{}`: the data read already raised or succeeded, and
    origin is advisory only.
    """
    text = Path(path).read_text(encoding="utf-8")
    if has_conflict_markers(text):
        if _tolerate.get():
            return {}
        raise ConfigConflict(path)
    out: dict[str, int] = {}
    section: str | None = None
    in_string: str | None = None
    in_array: int = 0
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if in_string is not None:
            if in_string in raw:
                in_string = None
            continue
        if line.startswith("#") or not line:
            continue
        if in_array:
            in_array = _array_depth(in_array, line)
            if "]" in line:
                continue
        if line.startswith("[["):
            right = line.find("]]")
            section = line[2:right].replace("!", "").split("#", 1)[0].strip()
            out.setdefault(section, n)
            continue
        if line.startswith("["):
            section = line[1 : line.find("]")].replace("!", "").split("#", 1)[0].strip()
            out.setdefault(section, n)
            continue
        if "=" in line:
            key = line.split("=", 1)[0].strip()
            value = line.split("=", 1)[1].strip()
            if key:
                dotted = f"{section}.{key}" if section else key
                out.setdefault(dotted, n)
                if _opens_multiline(value):
                    in_string = _opens_multiline(value)
                elif value.startswith("["):
                    in_array = _array_depth(0, value)
    return out


class DropinError(ValueError):
    """A drop-in directory cannot be read as one table: a file that does not parse (named,
    with the line the TOML parser gives) or a table two files both define."""


def _defines(table: dict[str, Any]) -> bool:
    """Whether ``table`` holds a value of its own, so it is DEFINED (not a bare container of
    sub-tables such as `[gate]` over `[gate.a]` and `[gate.b]`)."""
    return any(not isinstance(v, dict) for v in table.values())


def _merge_into(
    into: dict[str, Any],
    new: dict[str, Any],
    owner: dict[tuple[str, ...], str],
    file: str,
    path: tuple[str, ...],
    same_table: str,
) -> None:
    for key, val in new.items():
        here = (*path, key)
        if key not in into:
            into[key] = val
            _own(owner, here, val, file)
        elif isinstance(val, dict) and isinstance(into[key], dict):
            if same_table == "error" and _defines(val) and _defines(into[key]):
                raise DropinError(
                    f"table [{'.'.join(here)}] is defined in both {owner.get(here, '?')} and {file}"
                )
            if _defines(val):
                owner[here] = file  # the first file to give the table values of its own
            _merge_into(into[key], val, owner, file, here, same_table)
        elif same_table == "merge":
            into[key] = val
        else:
            raise DropinError(
                f"key {'.'.join(here)} is set in both {owner.get(here, '?')} and {file}"
            )


def _own(owner: dict[tuple[str, ...], str], path: tuple[str, ...], val: Any, file: str) -> None:
    if not isinstance(val, dict) or _defines(val):
        owner[path] = file
    if isinstance(val, dict):
        for k, v in val.items():
            _own(owner, (*path, k), v, file)


def dropin_files(directory: Path) -> list[Path]:
    """The regular `*.toml` files of ``directory`` in name order; `[]` when it is not there
    (a directory or dangling link named `x.toml` is no drop-in)."""
    root = Path(directory)
    if not root.is_dir():
        return []
    return sorted(p for p in root.glob("*.toml") if p.is_file())


def read_joined(found: list[Path]) -> dict[str, Any]:
    """The tables of ``found`` parsed as ONE text: every command loads them, and a parser started once
    per file took twice as long. `{}` when that would not surely read as file by file (a file that does
    not begin with a table or whose table is not in the result, conflict markers, a table in two files,
    a file that cannot be read, bad TOML): `read_dropin_dir` then reads them one at a time and names the file at fault."""
    try:
        texts = [_layer_text(p).lstrip() for p in found]
    except (OSError, ValueError):  # unreadable, or no UTF-8
        return {}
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


def read_dropin_dir(directory: Path, *, same_table: str = "error") -> dict[str, Any]:
    """The merged tables of every `*.toml` in ``directory``, read in name order (the systemd
    `.d` model: the directory is the unit of ownership, the name orders it). A directory that
    is not there reads as empty.

    ``same_table="error"`` (the shipped layer): a table two files both define raises
    `DropinError` naming both; sub-tables may be spread over files (a table's own values in
    one file, its `[table.sub]` in another).
    ``"merge"`` (a project's `conf.d`): the later file wins key by key. A file that does not
    parse raises `DropinError` naming file and line; one holding merge-conflict markers raises
    `ConfigConflict`, as `read_toml` does.
    """
    if same_table not in ("error", "merge"):
        raise ValueError(f"same_table is 'error' or 'merge', not {same_table!r}")
    merged: dict[str, Any] = {}
    owner: dict[tuple[str, ...], str] = {}
    for path in dropin_files(directory):
        try:
            table = read_toml(path)
        except ValueError as exc:  # TOMLDecodeError says "(at line N, column M)"
            raise DropinError(f"{path}: {exc}") from exc
        _merge_into(merged, table, owner, path.name, (), same_table)
    return merged
