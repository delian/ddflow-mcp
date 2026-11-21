"""`ddflow verify-filed`: what a report says was filed, read back from the state.

A report that "15 tasks and a phase were filed" is a claim (rule r-never-trust-reports).
This module takes the expectation -- ids, or a manifest of records with kind, phase, needs
and tags -- and compares each with the fold of the log, the one reader every other command
uses. Each expectation is answered OK, MISSING (no such record) or WRONG (a field, what was
expected, what is there). A record that is not there is never OK; an expectation that names
a field this module does not know is refused, not skipped, so a typo cannot read as a pass.

Pure: it reads a `State` and a mapping, nothing else. Loading the log and the manifest file,
and the exit codes, are the caller's (`api/verify_filed.py`).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..adapters import toml as TOML
from ..core.records import State

OK, MISSING, WRONG = "OK", "MISSING", "WRONG"

#: The fields a manifest record may state. `id` names the record; the rest are compared.
FIELDS = ("kind", "phase", "needs", "tags", "state")
_KNOWN = frozenset(("id", *FIELDS))
#: Kinds that are not a work item: looked up in their own table of the state.
_OTHER_TABLES = {"bug": "bugs", "lesson": "lessons", "decision": "decisions", "rule": "rules"}


class ManifestError(ValueError):
    """The manifest cannot be read or is not a list of expectations (exit 2, never a pass)."""


@dataclass(frozen=True)
class Mismatch:
    field: str
    expected: Any
    found: Any

    def as_dict(self) -> dict[str, Any]:
        return {"field": self.field, "expected": self.expected, "found": self.found}


@dataclass(frozen=True)
class Verdict:
    id: str
    status: str
    mismatches: tuple[Mismatch, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "mismatches": [m.as_dict() for m in self.mismatches],
        }


@dataclass
class Result:
    verdicts: list[Verdict] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        c = {OK: 0, MISSING: 0, WRONG: 0}
        for v in self.verdicts:
            c[v.status] += 1
        return c

    @property
    def all_ok(self) -> bool:
        return bool(self.verdicts) and all(v.status == OK for v in self.verdicts)

    def as_data(self) -> dict[str, Any]:
        return {"counts": self.counts, "records": [v.as_dict() for v in self.verdicts]}


def _strs(value: Any, what: str, rec: str) -> list[str]:
    """A list of strings from a manifest value (a bare string is one element)."""
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple)) and all(isinstance(x, str) for x in value):
        return list(value)
    raise ManifestError(f"record {rec!r}: {what} must be a string or a list of strings")


def _document(text: str, *, toml: bool) -> Any:
    try:
        return TOML.TomlLibIo().loads(text) if toml else json.loads(text)
    except (TOML.TomlError, json.JSONDecodeError) as e:
        raise ManifestError(f"the manifest is not valid {'TOML' if toml else 'JSON'}: {e}") from e


def _split(doc: Any, *, toml: bool) -> tuple[Mapping[str, Any], list[Any]]:
    """The `defaults` table and the record list of a parsed manifest."""
    if isinstance(doc, list):
        defaults, records = {}, doc
    elif isinstance(doc, dict):
        defaults = doc.get("defaults", {})
        records = doc.get("record") if toml else doc.get("records", doc.get("record"))
    else:
        raise ManifestError("the manifest must be a table or a list of records")
    if not isinstance(records, list) or not records:
        raise ManifestError("the manifest lists no records (`[[record]]` / `records`)")
    if not isinstance(defaults, dict) or "id" in defaults:
        raise ManifestError("`defaults` must be a table of fields, without an id")
    return defaults, records


def _merged(rec: Any, defaults: Mapping[str, Any]) -> dict[str, Any]:
    """One record with the defaults under it; unknown fields and a bad kind are errors."""
    if not isinstance(rec, dict) or not isinstance(rec.get("id"), str) or not rec["id"]:
        raise ManifestError(f"every record needs a string id; got {rec!r}")
    merged = {**defaults, **rec}
    if "kind" in merged and not isinstance(merged["kind"], str):
        raise ManifestError(f"record {rec['id']!r}: kind must be a string")
    unknown = sorted(set(merged) - _KNOWN)
    if unknown:
        raise ManifestError(
            f"record {rec['id']!r}: unknown field(s) {', '.join(unknown)}; known: "
            + ", ".join(sorted(_KNOWN))
        )
    return merged


def parse(text: str, *, toml: bool) -> list[dict[str, Any]]:
    """The expectations of a manifest: each a dict with `id` and any of `FIELDS`.

    TOML: ``[defaults]`` (fields every record inherits) and ``[[record]]`` tables. JSON: an
    object with the same two keys, or a bare list of records. A record's own field replaces
    the default; an unknown field, a record without an id or an empty manifest is an error."""
    defaults, records = _split(_document(text, toml=toml), toml=toml)
    return [_merged(rec, defaults) for rec in records]


def load(path: Path) -> list[dict[str, Any]]:
    """`parse` of a file; the format is its extension (.toml, else JSON)."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ManifestError(f"cannot read the manifest {path}: {e}") from e
    return parse(text, toml=Path(path).suffix.lower() == ".toml")


def expectations(
    ids: Iterable[str], *, kind: str = "", phase: str = "", tags: Iterable[str] = ()
) -> list[dict[str, Any]]:
    """The expectations of plain ids: each must exist, and carry what was asked for them all."""
    ids = [ids] if isinstance(ids, str) else ids  # a bare string is one id, not its letters
    tags = [tags] if isinstance(tags, str) else tags
    shared: dict[str, Any] = {}
    if kind:
        shared["kind"] = kind
    if phase:
        shared["phase"] = phase
    if tags:
        shared["tags"] = list(tags)
    return [{"id": i, **shared} for i in ids]


def _same(a: Iterable[str], b: Iterable[str]) -> bool:
    return sorted(a) == sorted(b)


def _check_item(st: State, exp: Mapping[str, Any], needs_match: str) -> Verdict:
    rid = exp["id"]
    it = st.items.get(rid)
    if it is None or it.removed:
        return Verdict(rid, MISSING)
    bad: list[Mismatch] = []
    if "kind" in exp and it.kind != exp["kind"]:
        bad.append(Mismatch("kind", exp["kind"], it.kind))
    if "phase" in exp and it.parent != exp["phase"]:
        bad.append(Mismatch("phase", exp["phase"], it.parent))
    if "state" in exp and it.state != exp["state"]:
        bad.append(Mismatch("state", exp["state"], it.state))
    if "needs" in exp:
        want = _strs(exp["needs"], "needs", rid)
        ok = set(want) <= set(it.needs) if needs_match == "superset" else _same(want, it.needs)
        if not ok:
            bad.append(Mismatch("needs", sorted(want), sorted(it.needs)))
    if "tags" in exp:
        want = _strs(exp["tags"], "tags", rid)
        if not set(want) <= set(it.tags):
            bad.append(Mismatch("tags", sorted(want), sorted(it.tags)))
    return Verdict(rid, WRONG if bad else OK, tuple(bad))


def _check_other(st: State, exp: Mapping[str, Any]) -> Verdict:
    """A bug, lesson, decision or rule: existence, and nothing else it cannot state."""
    rid, kind = exp["id"], exp["kind"]
    table = getattr(st, _OTHER_TABLES[kind], None)
    if not isinstance(table, Mapping) or rid not in table:
        for other, name in _OTHER_TABLES.items():  # the id exists as another kind: say which
            if other != kind and rid in (getattr(st, name, None) or {}):
                return Verdict(rid, WRONG, (Mismatch("kind", kind, other),))
        return Verdict(rid, MISSING)
    extra = [f for f in FIELDS if f != "kind" and f in exp]
    if extra:
        bad = tuple(Mismatch(f, exp[f], f"(a {kind} has no {f})") for f in extra)
        return Verdict(rid, WRONG, bad)
    return Verdict(rid, OK)


def check(st: State, exps: Iterable[Mapping[str, Any]], *, needs_match: str = "exact") -> Result:
    """Every expectation against ``st``. A record of ANOTHER kind than expected is WRONG
    (kind, expected, found): a bug id given where a task was expected is not a task."""
    res = Result()
    for exp in exps:
        rid, kind = exp["id"], exp.get("kind", "")
        if kind in _OTHER_TABLES:
            as_item = st.items.get(rid)
            if as_item is not None and not as_item.removed:
                res.verdicts.append(Verdict(rid, WRONG, (Mismatch("kind", kind, as_item.kind),)))
            else:
                res.verdicts.append(_check_other(st, exp))
            continue
        v = _check_item(st, exp, needs_match)
        if v.status == MISSING:
            for other, table in _OTHER_TABLES.items():
                if rid in (getattr(st, table, None) or {}):
                    v = Verdict(rid, WRONG, (Mismatch("kind", kind or "(a work item)", other),))
                    break
        res.verdicts.append(v)
    return res


def render(res: Result) -> str:
    """One line per expectation, the WRONG ones with every field's two values, then a tally."""
    lines = []
    for v in res.verdicts:
        lines.append(f"{v.status:<7} {v.id}")
        lines += [
            f"          {m.field}: expected {m.expected!r}, found {m.found!r}" for m in v.mismatches
        ]
    c = res.counts
    lines.append(f"{c[OK]} OK, {c[MISSING]} MISSING, {c[WRONG]} WRONG of {len(res.verdicts)}")
    return "\n".join(lines)
