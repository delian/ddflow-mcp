"""`update --landed` and `--landed-paths`: the fields they record, verified against git."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from ...core import outcome as O
from ...infra import worktree as W
from ...services import landed as LD
from ...services.asked import Asked, ask


def _base_of(repo: Path, cfg, it, asked: Asked) -> str:
    return (
        it.base
        or cfg.worktree.base_ref
        or ask(asked, ("default-branch",), lambda: W.default_branch(repo))
    )


def _landing_fields(
    repo: Path,
    cfg,
    it,
    landed: str | None,
    paths: list[str] | None,
    fields: dict[str, Any],
    asked: Asked,
    *,
    rebinding: bool,
) -> O.Outcome | None:
    """Add to ``fields`` what ``--landed`` and ``--landed-paths`` record, or the refusal."""
    # Checked against the globs this same edit leaves the item with.
    it2 = replace(it, globs=fields.get("globs", it.globs))
    if landed is not None:
        got = _landed_fields(repo, cfg, it2, landed, asked)
        if isinstance(got, O.Outcome):
            return got
        fields.update(got)
    if paths is not None:
        restriction = _landed_paths_fields(repo, it2, paths, fields, asked)
        if not isinstance(restriction, O.Outcome):
            fields.update(restriction)
        elif restriction.exit != O.NOTHING or not (fields or rebinding):
            return restriction  # "no change to the restriction" never drops the other edits
    return None


def _landed_fields(repo: Path, cfg, it, spec: str, asked: Asked) -> dict[str, Any] | O.Outcome:
    """``landed_before``/``landed_after`` for ``--landed``, verified, or the refusal."""
    if it.landed_before and it.landed_after:
        return O.refused("item.updated", f"{it.id} already has a landed range", id=it.id)
    got = ask(asked, ("parse", spec), lambda: LD.parse(repo, spec))
    if isinstance(got, str):
        return O.failed("item.updated", f"{it.id}: {got}", id=it.id)
    base = _base_of(repo, cfg, it, asked)
    key = ("landed", tuple(it.globs), base, *got)
    bad = ask(asked, key, lambda: LD.check(repo, it, base, *got))
    if bad:
        return O.failed("item.updated", f"{it.id}: --landed {spec}: {bad}", id=it.id)
    return {"landed_before": got[0], "landed_after": got[1]}


def _landed_paths_fields(
    repo: Path, it, paths: list[str], fields: dict[str, Any], asked: Asked
) -> dict[str, Any] | O.Outcome:
    """``landed_paths`` for ``--landed-paths``, verified against the item's landed range --
    the one ``--landed`` records in the same update, or the one already on record -- or the
    refusal. Recordable AGAIN to correct a wrong restriction (re-verified the same way),
    and cleared with an empty value (roborev: a one-way restriction poisons the
    pipeline forever)."""
    before = fields.get("landed_before") or it.landed_before
    after = fields.get("landed_after") or it.landed_after
    if not before or not after:
        return O.refused(
            "item.updated",
            f"{it.id}: --landed-paths needs a landing to restrict: record one with "
            "`ddflow update <id> --landed <sha>`, or pass both together",
            id=it.id,
        )
    paths = [p for p in paths if p]
    if not paths:
        if not it.landed_paths:
            return O.nothing("item.updated", f"{it.id} has no path restriction to clear", id=it.id)
        # Empty = clear: a recorded restriction can always be taken back.
        return {"landed_paths": []}
    if paths == it.landed_paths:
        return O.nothing(
            "item.updated", f"{it.id} already restricts its landing to those paths", id=it.id
        )
    key = ("landed-paths", tuple(it.globs), before, after, tuple(paths))
    bad = ask(asked, key, lambda: LD.check_paths(repo, it, before, after, paths))
    if bad:
        return O.failed(
            "item.updated", f"{it.id}: --landed-paths {', '.join(paths)}: {bad}", id=it.id
        )
    return {"landed_paths": paths}
