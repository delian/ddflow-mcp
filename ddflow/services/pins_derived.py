"""Derived pins: generator output that needs no consent (PIN-derived-auto).

A pin is DERIVED when `[pins].derived` names it (a README table, the knob table, default.toml):
re-recording it can only reflect the code, so an agent's `pins regenerate` does it without an
approval, provided the recipe's own `check` proves the result, no generated region carried a
hand edit, and nothing outside a generated region changed. Pure functions here; the door
(`api.pin_derived`) runs the recipes and records the event.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from fnmatch import fnmatchcase
from pathlib import Path

from ..core.digest import content_digest

#: `<!-- ddflow:begin NAME sha=<12 hex> -->` ... `<!-- ddflow:end NAME -->` (D-doc-regions).
_REGION = re.compile(
    r"^<!-- ddflow:begin (?P<name>\S+) sha=(?P<sha>[0-9a-f]{12}) -->\r?\n"
    r"(?P<body>.*?)\r?\n?^<!-- ddflow:end (?P=name) -->\r?$",
    re.M | re.S,
)


def matches(name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatchcase(name, p) for p in patterns)


def is_derived(name: str, derived: Sequence[str], behavioural: Sequence[str]) -> bool:
    """Derived only when listed so and NOT also listed behavioural (the safer reading wins)."""
    return matches(name, derived) and not matches(name, behavioural)


_BEGIN_LOOSE = re.compile(r"<!--\s*ddflow:begin\s+(?P<name>\S+)")
_END_LOOSE = re.compile(r"<!--\s*ddflow:end\s+(?P<name>\S+)")


def hand_edited(text: str) -> list[str]:
    """The names of the generated regions in ``text`` that were edited by hand: the body no
    longer hashes to the sha its begin marker recorded, or a begin/end marker was damaged (a
    marker that no longer forms a region with its partner)."""
    whole = {m["name"] for m in _REGION.finditer(text)}
    begun = {m["name"] for m in _BEGIN_LOOSE.finditer(text)}
    ended = {m["name"] for m in _END_LOOSE.finditer(text)}
    bad = sorted((begun | ended) - whole)
    for m in _REGION.finditer(text):
        body = m["body"].replace("\r\n", "\n")
        if content_digest(body, length=12) != m["sha"]:
            bad.append(m["name"])
    return bad


#: Counts in the prose around a table ("1226 knobs across 107 sections") follow the table the
#: generator renders: digits outside a region may change, the words may not.
_NUMBER = re.compile(r"\d+")


def outside(text: str) -> str:
    """``text`` without its generated regions (markers included) and with its numbers blanked:
    what a generator must leave as it was."""
    return _NUMBER.sub("#", _REGION.sub("", text))


def read_all(repo: Path, files: Iterable[str]) -> dict[str, bytes | None]:
    """``{file: bytes or None}`` for every file under ``files`` (a directory is walked)."""
    out: dict[str, bytes | None] = {}
    for f in files:
        p = Path(repo) / f
        names = sorted(q for q in p.rglob("*") if q.is_file()) if p.is_dir() else [p]
        for q in names:
            try:
                out[str(q.relative_to(repo))] = q.read_bytes()
            except FileNotFoundError:
                out[str(q.relative_to(repo))] = None
    return out


def outside_changed(before: dict[str, bytes | None], after: dict[str, bytes | None]) -> list[str]:
    """The files whose text OUTSIDE the generated regions differs between the two readings. A
    file that holds no region is wholly generated (default.toml): never listed."""
    changed = []
    for f in sorted({*before, *after}):
        old, new = before.get(f), after.get(f)
        if old is None:
            continue  # created by the run: a wholly generated file
        try:
            a = old.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if not _REGION.search(a):
            continue  # no region: wholly generated, the run may rewrite or drop it
        if new is None:
            changed.append(f)  # a document with hand-written text was deleted
            continue
        try:
            if outside(a) != outside(new.decode("utf-8")):
                changed.append(f)
        except UnicodeDecodeError:
            changed.append(f)
    return sorted(changed)
