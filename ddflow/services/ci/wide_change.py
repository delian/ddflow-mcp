"""Is a change too wide to be judged by part of the suite (CI-wide-change-full-run)?

A partial run and a deferred one let a change merge before most of the tests it reaches have run.
For a change to a widely used entry point, or one that reaches far past the budget, that turned
main red. Such a change takes the whole suite in `ddflow ci run`, and `ddflow merge` waits for
it. Both measures are settings and off unless a project sets them.

Ports and adapters: none of its own. Git is read through `testselect`, the settings and the
recorded gate are passed in.
"""

from __future__ import annotations

from pathlib import Path

from ...config import Config
from ...core.bookkeeping import is_state
from ...core.globs import match as globs_match
from .. import logblobs as LB
from ..testscope import limits
from ..testselect import changed_files, select


def why_wide(cfg: Config, tree: Path, base: str, changed: list[str] | None = None) -> str:
    """Why the change of ``tree`` against ``base`` is wide, or "". Unknown changes are not: the
    run itself takes the whole suite when git cannot say what changed."""
    paths, from_cut = cfg.ci.wide_change_paths, cfg.ci.wide_change_cut
    if not paths and not from_cut:
        return ""
    if changed is None:
        changed = changed_files(tree, base)
    changed = [c for c in changed or [] if not is_state(c)]
    hits = [c for c in changed if any(globs_match(c, g) for g in paths)]
    if hits:
        more = f" (and {len(hits) - 1} more)" if len(hits) > 1 else ""
        return f"{hits[0]}{more} is in [ci].wide_change_paths"
    if not from_cut or not changed:
        return ""
    sel = select(tree, base, changed=changed, **limits(cfg))
    if sel is None:
        return ""
    if sel.full:
        return f"{sel.full} ([ci].wide_change_cut)"
    if len(sel.cut) >= from_cut:
        return (
            f"{len(sel.cut)} reached test files are past the budget "
            f"([ci].wide_change_cut = {from_cut})"
        )
    return ""


def judged_whole(record) -> bool:
    """Whether the recorded ci gate judged the whole suite: passed on the full scope, or partial
    there only because the base is red too (a red main must not block its own fix)."""
    if record is None:
        return False
    scope = LB.value(record.evidence, "ci_scope")
    if not isinstance(scope, dict) or scope.get("scope") != "full":
        return False
    baseline = LB.value(record.evidence, "baseline")
    red = isinstance(baseline, dict) and baseline.get("red") is True
    return record.outcome == "passed" or (record.outcome == "partial" and red)
