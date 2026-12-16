"""What an item was written against: the base branch and its tip (INT-written-at).

A task or phase describes the code as it was when the description was written. The writer
records that commit, ``written_at = {"base", "sha"}``, on the event that adds an item and on
every event that edits its description (`DESCRIPTION`), so `services.freshness` measures from a
recorded commit and not from a lookup by time, which a history rewrite or a clock skew moves
silently. It is a fact about the moment of writing, like the event's time: no surface takes it
as a parameter.

`stamp` asks git (one `rev-parse`, through the drift port) and is called BEFORE the events lock
(Block-git-under-events-lock); a base that does not resolve gives ``{}``, and then nothing is
recorded and nothing is claimed. `of` and `stamped` are pure."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from ...core.records.items import DESCRIPTION, WRITTEN_AT, written_at_of
from ...infra import worktree as W
from .. import drift as D

__all__ = [
    "DESCRIPTION",
    "WRITTEN_AT",
    "describes",
    "of",
    "stamp",
    "stamp_for",
    "stamped",
    "stamps",
]


def stamp(repo: Path, base: str = "") -> dict[str, str]:
    """``{"base", "sha"}`` for ``base`` (default: the repository's default branch) as it stands
    now, or ``{}`` when git cannot say."""
    try:
        base = base or W.default_branch(repo)
        sha = D.stamp(repo, base).strip() if base else ""
    except OSError:  # no git to ask: the same answer as a base that does not resolve
        return {}
    return written_at_of({WRITTEN_AT: {"base": base, "sha": sha}})


def stamps(repo: Path, bases: Iterable[str]) -> dict[str, dict[str, str]]:
    """``{base: its stamp}`` for each of ``bases`` git can answer for, asked once each ("" is
    the default branch: the base of an item nothing has bound yet). For a writer that edits
    several items, or one it will only know under the events lock: asked BEFORE the lock."""
    asked = {base: stamp(repo, base) for base in dict.fromkeys(bases)}
    return {base: at for base, at in asked.items() if at}


def stamp_for(asked: Mapping[str, dict[str, str]] | None, it: Any) -> dict[str, str]:
    """The stamp `stamps` took for the base ``it`` has NOW, read under the lock, or none: an
    item whose base moved since git was asked, or one nobody asked about, is not stamped with
    another branch's tip, and git is not asked again under the lock."""
    return ((asked or {}).get(it.base) or {}) if it is not None else {}


def of(data: Mapping[str, Any]) -> dict[str, str]:
    """The stamp an event payload carries, or ``{}`` (none, or not a stamp)."""
    return written_at_of(data)


def describes(fields: Mapping[str, Any]) -> bool:
    """Does an edit of ``fields`` rewrite the item's description?"""
    return any(f in fields for f in DESCRIPTION)


def stamped(fields: Mapping[str, Any], at: Mapping[str, str]) -> dict[str, Any]:
    """``fields`` as the event records them: with the stamp ``at`` when they edit the
    description and there is one. A copy: the caller reports the fields it was asked to change."""
    out = dict(fields)
    if at and describes(fields):
        out[WRITTEN_AT] = dict(at)
    return out
