"""Members of one lane-extension family, compared: every difference is a listed row (OC-kilo-diff-check).

Harnesses launched by the same lane extension (the opencode family: opencode and its fork kilo)
share one launch path, so a place where two members differ is where a trial of one says nothing
about the other. ``differences`` derives those places from the shipped descriptors; the data file
``templates/harness_family_differences.toml`` lists each with a verdict (``intended``, ``gap`` with
the item that closes it, ``unverified`` with the probe that settles it) and also the differences
that are NOT descriptor values (a store only one member has a reader for). ``problems`` says what
the file does not list, lists without cause, or lists with another value.

No harness is named here: the families come from the lane-extension registry, so a third member
is compared with the others the day it is registered.
"""

from __future__ import annotations

import dataclasses
import json
import tomllib
from typing import Any

from ..infra import paths
from . import harnessreg

#: The data file, under the package's templates.
FILE = "harness_family_differences.toml"
VERDICTS = ("intended", "gap", "unverified")
#: Row kinds: a value of the two descriptors, or a behaviour of ddflow's own code and stores.
DESCRIPTOR, BEHAVIOUR = "descriptor", "behaviour"
#: Descriptor fields that are a member's identity or provenance, not a comparable fact.
IDENTITY = frozenset({"id", "rank", "title", "verified", "facts", "given"})
#: What stands for a member's own id when two values are compared: `.kilo/skills` and
#: `.opencode/skills` are the same convention, `.kilo/plugin/` and `.opencode/plugins/` are not.
SELF = "{self}"
ABSENT = "(not given)"


def families() -> dict[str, tuple[str, ...]]:
    """transport -> the harnesses the lane-extension registry launches with it, for every
    transport that has more than one."""
    from .lanes import prepare as PR  # the registry lives with the extensions (no cycle at import)

    by: dict[str, list[str]] = {}
    for name in PR.EXTENSIONS.names():
        by.setdefault(PR.EXTENSIONS[name].transport, []).append(name)
    return {t: tuple(sorted(ns)) for t, ns in sorted(by.items()) if len(ns) > 1}


def _plain(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in sorted(value.items())}
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    return value


def _text(value: Any) -> str:
    """One comparable spelling of a value; "" for a value that says nothing."""
    if value in (None, "", [], {}, (), False):
        return ""
    return value if isinstance(value, str) else json.dumps(_plain(value), sort_keys=True)


def flatten(h: harnessreg.Harness) -> dict[str, str]:
    """``section.key`` -> value of every comparable descriptor fact of ``h``. Prose (a key
    ending in ``note``) and the identity and provenance fields are left out; so is a value that
    says nothing (empty, or ``none = false``)."""
    out: dict[str, str] = {}
    for f in dataclasses.fields(h):
        value = getattr(h, f.name)
        if f.name in IDENTITY or value is None:
            continue
        if f.name == "reserved":
            for name, sec in sorted(value.items()):
                out.update(_section(name, {"none": sec.none, **sec.values}))
        elif dataclasses.is_dataclass(value):
            out.update(_section(f.name, _plain(value)))
        elif _text(value):
            out[f.name] = _text(value)
    return out


def _section(name: str, table: dict[str, Any]) -> dict[str, str]:
    return {
        f"{name}.{k}": _text(v) for k, v in table.items() if not k.endswith("note") and _text(v)
    }


def _agree(values: dict[str, str]) -> bool:
    """The members say the same: literally, or once each one's own id is taken out."""
    if len(set(values.values())) == 1:
        return True
    return len({v.replace(m, SELF).replace(m.upper(), SELF) for m, v in values.items()}) == 1


def _whole_section(section: str, flat: dict[str, dict[str, str]]) -> dict[str, str]:
    """member -> the keys it gives in ``section`` as one text, ``ABSENT`` for none."""
    out = {}
    for m, f in flat.items():
        keys = [
            (k.partition(".")[2], v) for k, v in sorted(f.items()) if k.partition(".")[0] == section
        ]
        out[m] = ", ".join(f"{k} = {v}" for k, v in keys) or ABSENT
    return out


def differences(members: tuple[str, ...]) -> dict[str, dict[str, str]]:
    """field -> {member: value} for every field on which the shipped descriptors of ``members``
    do not agree. A section only some members give is ONE entry under the section's name
    (``ABSENT`` for those without it, the keys it holds for the others), not one per key."""
    flat = {m: flatten(h) for m in members if (h := harnessreg.get(m)) is not None}
    sections = {m: {k.partition(".")[0] for k in f if "." in k} for m, f in flat.items()}
    everywhere = set.intersection(*sections.values()) if sections else set()
    partial = set().union(*sections.values()) - everywhere
    out = {section: _whole_section(section, flat) for section in sorted(partial)}
    for field in sorted({k for f in flat.values() for k in f}):
        values = {m: f.get(field, "") for m, f in flat.items()}
        if field.partition(".")[0] not in partial and not _agree(values):
            out[field] = values
    return out


def rows() -> list[dict[str, Any]]:
    """The listed differences, as the data file gives them."""
    text = (paths.package_dir() / "templates" / FILE).read_text(encoding="utf-8")
    return list(tomllib.loads(text).get("difference", []))


def _row_problems(row: dict[str, Any], members: tuple[str, ...]) -> list[str]:
    field = str(row.get("field", ""))
    out = []
    if row.get("verdict") not in VERDICTS:
        out.append(f"{field}: verdict must be one of {', '.join(VERDICTS)}")
    if row.get("kind") not in (DESCRIPTOR, BEHAVIOUR):
        out.append(f"{field}: kind must be {DESCRIPTOR} or {BEHAVIOUR}")
    if row.get("verdict") == "gap" and not row.get("owner"):
        out.append(f"{field}: a gap names the item that closes it (owner)")
    if row.get("verdict") == "unverified" and not row.get("probe"):
        out.append(f"{field}: an unverified difference names the probe that settles it")
    if not row.get("why"):
        out.append(f"{field}: no why")
    if set(row.get("values", {})) != set(members):
        out.append(f"{field}: values must name exactly {', '.join(members)}")
    return out


def _family_problems(transport: str, members: tuple[str, ...], mine: list[dict]) -> list[str]:
    unread = [m for m in members if harnessreg.get(m) is None]
    if unread:  # nothing can be compared: say that, not "remove its row" for every listed one
        return [f"{transport}: no descriptor can be read for {', '.join(unread)}"]
    out = [p for r in mine for p in _row_problems(r, members)]
    keys = [(str(r.get("kind")), str(r.get("field"))) for r in mine]
    out += [
        f"{transport}: {f} has more than one {k} row"
        for k, f in sorted(set(keys))
        if keys.count((k, f)) > 1
    ]
    desc = {str(r.get("field")): r for r in mine if r.get("kind") == DESCRIPTOR}
    found = differences(members)
    out += [
        f"{transport}: unlisted difference {f}: {found[f]}" for f in sorted(set(found) - set(desc))
    ]
    out += [
        f"{transport}: listed difference {f} is gone: remove its row"
        for f in sorted(set(desc) - set(found))
    ]
    out += [
        f"{transport}: {f} is listed as {desc[f].get('values')}, the descriptors say {found[f]}"
        for f in sorted(set(desc) & set(found))
        if dict(desc[f].get("values", {})) != found[f]
    ]
    return out


def problems(family: str | None = None) -> list[str]:
    """What is wrong between the shipped descriptors and the data file, [] when they agree: a
    difference the file does not list, a listed one that is gone, one listed with another value
    or twice, and a row that lacks what its verdict needs."""
    out: list[str] = []
    listed = rows()
    known = families()
    for transport, members in known.items():
        if family in (None, transport):
            mine = [r for r in listed if r.get("family") == transport]
            out.extend(_family_problems(transport, members, mine))
    out.extend(
        f"{r.get('field')}: family {r.get('family')!r} is no lane-extension family"
        for r in listed
        if r.get("family") not in known
    )
    return out
