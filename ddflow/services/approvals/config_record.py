"""What the config files said the last time ddflow wrote them or a person settled them
(B710499fb50).

`config_guard` judges a write made through ddflow. A file edited by hand, by a shell command the
hook does not read, or by a merge is outside it. So the settings it protects are kept in
`.ddflow/local/config-record.json`, and `drift` names those whose value changed since in a way the
guard would have refused.

What the record can and cannot show: it shows THAT a protected value changed outside ddflow. It
does not show who changed it, and it proves nothing against a process that also rewrites the record
(same user, same rights). A record that cannot be read, or not made, is said, never
taken for "no change". The first record is the state it was made from: nothing before it is vouched
for. It reports; it never changes which value applies.

Ports and adapters: a service; files are read and written through `adapters.fsio` and
`adapters.toml`, the judgement is `config_guard`'s, and no new port is introduced.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ...adapters.fsio import LockTimeout, atomic_write, file_lock, read_text
from ...adapters.toml import TomlLibIo
from ...config import RENAMED, Config
from ...config_sections._layers import read_toml
from ...infra import tomlcfg as TC
from . import config_guard as CG

NAME = "config-record.json"
#: The files whose settings are in force, in the order they are read (later wins).
OWN = "gates.toml"
LOCK_WAIT_S = 2.0
#: The most settings one note names, and the characters it shows of a value.
NAMED = 6
VALUE_CHARS = 60
_SOFT = (OSError, ValueError, LookupError, TypeError, AttributeError, LockTimeout)

#: ``{"section.knob" or "gate.<id>.<field>": value}`` as the files say it.
Said = dict[str, Any]


def path_of(repo: Path) -> Path:
    return Path(repo) / ".ddflow" / "local" / NAME


def files(repo: Path) -> tuple[Path, ...]:
    """The files that decide the protected settings."""
    return TC.config_paths(Path(repo), OWN)


def said_by(tables: Iterable[Mapping[str, Any]]) -> Said:
    """What parsed config ``tables`` say together, the later over the earlier."""
    out: Said = {}
    for table in tables:
        for section, knobs in table.items():
            if not isinstance(knobs, dict):
                continue
            for knob, value in knobs.items():
                if section == "gate" and isinstance(value, dict):
                    out.update({f"gate.{knob}.{field}": v for field, v in value.items()})
                    continue
                key = f"{section}.{knob}"
                out[RENAMED[key][0] if key in RENAMED else key] = value
    return json.loads(json.dumps(out, default=str))


def _table(path: Path, text: str | None) -> dict[str, Any]:
    """The table in ``path`` ({} when there is no such file), or in ``text`` when that is given."""
    if text is not None:
        return TomlLibIo().loads(text)
    try:
        return read_toml(path)
    except FileNotFoundError:
        return {}


def state(repo: Path, texts: Mapping[Path, str] | None = None) -> Said | None:
    """What the files say now (``texts``: a file's text taken instead of its content), or None when
    one cannot be read: its own finding, reported elsewhere."""
    given = {p.resolve(): t for p, t in (texts or {}).items()}
    try:
        return said_by(_table(p, given.get(p.resolve())) for p in files(repo))
    except Exception as exc:  # any unreadable layer, a merge conflict included
        if isinstance(exc, _SOFT) or hasattr(exc, "exit_code"):
            return None
        raise


def states(
    repo: Path, path: Path, prev: str, text: str
) -> tuple[Said | None, Said | None, frozenset[str]]:
    """(what the files say with ``prev`` in ``path``, what they say with ``text`` there, the keys
    ``text`` itself decides). The other files are read once, so the two differ by this write alone,
    whatever another hand does meanwhile."""
    path = Path(path).resolve()
    try:
        tables = {
            p.resolve(): _table(p, "") if p.resolve() == path else _table(p, None)
            for p in files(repo)
        }
        old, new = (said_by({**tables, path: _table(path, t)}.values()) for t in (prev, text))
        own = said_by([_table(path, text)])
    except Exception as exc:  # as in `state`
        if isinstance(exc, _SOFT) or hasattr(exc, "exit_code"):
            return None, None, frozenset()
        raise
    return old, new, frozenset(k for k, v in own.items() if new.get(k) == v)


def _tables(said: Said) -> dict[str, Any]:
    """``said`` as the tables `config_guard` compares, over the built-in values."""
    out = {name: asdict(getattr(Config(), name)) for name in CG.SECTIONS}
    gates: dict[str, Any] = {}
    for key, value in said.items():
        section, _, knob = key.partition(".")
        if section == "gate":
            gid, _, field = knob.rpartition(".")
            gates.setdefault(gid, {})[field] = value
        elif section in out:
            out[section][knob] = value
    return {**out, "gate": gates}


def loosened(before: Said, now: Said) -> list[str]:
    """The keys whose change from ``before`` to ``now`` needs a person, each judged alone."""
    base = _tables(before)
    found = []
    for key in sorted(k for k in {*before, *now} if before.get(k, _tables) != now.get(k, _tables)):
        one = dict(before)
        if key in now:
            one[key] = now[key]
        else:
            one.pop(key, None)
        if CG.problem(base, _tables(one)):
            found.append(key)
    return found


def _read(repo: Path) -> dict[str, Any] | None:
    """The record, {} when there is none yet, None when it cannot be read."""
    try:
        data = json.loads(read_text(path_of(repo)))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    coming = data.get("coming") if isinstance(data, dict) else None
    whole = isinstance(coming, list) and all(isinstance(change, dict) for change in coming)
    return data if whole and isinstance(data.get("said"), dict) else None


def _save(repo: Path, said: Said, coming: list[Said]) -> None:
    atomic_write(path_of(repo), json.dumps({"said": said, "coming": coming[-20:]}, sort_keys=True))


def drift(repo: Path) -> list[str]:
    """The protected settings changed outside ddflow since the record; the first look makes the
    record. [] when nothing can be compared: `note` says so for a record that cannot be read."""
    if not (Path(repo) / ".ddflow").is_dir():
        return []
    found: list[str] = []
    try:
        record, now = _read(repo), state(repo)
        if record is None or now is None:
            return []
        found, landed = _compared(record, now)
        if record and not landed:
            return found
        with file_lock(path_of(repo).with_suffix(".lock"), LOCK_WAIT_S):
            # read again: another process may have written the record since
            record, now = _read(repo), state(repo)
            if record is None or now is None:
                return found
            found, landed = _compared(record, now)
            if not record:
                _save(repo, now, [])
            elif landed:
                coming = [
                    {k: v for k, v in change.items() if k not in landed}
                    for change in record["coming"]
                ]
                _save(repo, {**record["said"], **landed}, [change for change in coming if change])
        return found
    except _SOFT:  # a lock not to be had included: what was compared stands
        return found


def _compared(record: dict[str, Any], now: Said) -> tuple[list[str], Said]:
    """(the changes nobody approved, those approved in a worktree that have now landed). Each
    approval settles its value once: it is then taken off the record's ``coming`` list, so going
    back and changing the setting by hand is a new change."""
    if not record:
        return [], {}
    found = loosened(record["said"], now)
    landed = {k: now[k] for k in found for c in record["coming"] if k in c and c[k] == now.get(k)}
    return [k for k in found if k not in landed], landed


def will_land(repo: Path, change: Said) -> None:
    """After a write ddflow judged and made in a linked worktree's copy: ``change`` is settled when
    it lands here."""
    try:
        with file_lock(path_of(repo).with_suffix(".lock"), LOCK_WAIT_S):
            record, now = _read(repo), state(repo)
            if record is not None and now is not None:
                _save(repo, record.get("said", now), [*record.get("coming", []), change])
    except _SOFT:  # a record is a check beside the write, never a reason to fail it
        return


def wrote(repo: Path, before: Said | None, now: Said | None, named: Iterable[str]) -> None:
    """After a write ddflow judged and made: what it changed is settled, and nothing else is.
    ``before`` and ``now`` are `states` of it, never what the files say by now: another hand may
    have been at them since. ``named``: keys settled though the file already said so."""
    try:
        with file_lock(path_of(repo).with_suffix(".lock"), LOCK_WAIT_S):
            record = _read(repo)
            if record is None or now is None or before is None:
                return
            said, coming = record.get("said", before), record.get("coming", [])
            changed = {k for k in {*before, *now} if before.get(k, _tables) != now.get(k, _tables)}
            for key in changed | set(named):
                if key in now:
                    said[key] = now[key]
                else:
                    said.pop(key, None)
            _save(repo, said, coming)
    except _SOFT:  # a record is a check beside the write, never a reason to fail it
        return


def note(repo: Path) -> str:
    """The one line doctor and the brief carry, "" when nothing changed outside ddflow."""
    if _read(repo) is None:
        return (
            "may have changed outside ddflow: .ddflow/local/config-record.json cannot be read, so "
            "nothing can be compared. The operator checks the config files, then deletes the record "
            "from their own shell; the next look starts a new one."
        )
    found = drift(repo)
    if not found:
        made = _read(repo) != {} or not (Path(repo) / ".ddflow").is_dir() or state(repo) is None
        return (
            ""
            if made
            else (
                "may change outside ddflow unseen: no record of the config files could be made in "
                ".ddflow/local/config-record.json, so nothing can be compared. Check that the "
                "directory can be written and has space; the next look tries again."
            )
        )
    was, now = (_read(repo) or {}).get("said", {}), state(repo) or {}
    more = f"; and {len(found) - NAMED} more" if len(found) > NAMED else ""
    changes = "; ".join(f"{k} was {_shown(was, k)}, is {_shown(now, k)}" for k in found[:NAMED])
    return (
        f"changed outside ddflow, and in force: {changes}{more}. Only a person may loosen these. "
        "The operator, in their own shell: confirm one with `ddflow config KEY VALUE` (add --local "
        "for this machine), undo it by writing the old value the same way, or confirm all by "
        "deleting .ddflow/local/config-record.json."
    )


def _shown(said: Said, key: str) -> str:
    """The value of ``key`` for a one-line note, cut; the built-in default when nothing sets it."""
    if key not in said:
        return "not set (the default)"
    text = json.dumps(said[key], ensure_ascii=False)
    return text if len(text) <= VALUE_CHARS else f"{text[:VALUE_CHARS]}..."
