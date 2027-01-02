"""What a `ci run` of an ordinary change takes beside the selection `ddflow tests` shows: asked of the
function that plans the run, so that the two say the same."""

from __future__ import annotations

from pathlib import Path

from ...config import Config
from .. import ci_scope as CS
from . import failed_first as FF
from . import guards as GD
from . import tree_guards as TG


def also_in_ci(cfg: Config, repo: Path, tree: Path, sel, items) -> dict:
    """The files that failed most often before in the gates of ``items``, how many of the reached ones
    the run keeps, how many files are above the bound, and the words. {} when it takes none."""
    entry = CS.tests_entry(tree)
    if sel.full or not sel.tests or not cfg.ci.failed_before or not entry or cfg.ci.command.strip():
        return {}
    tier = GD.tier(cfg, tree, repo=repo, changed=sel.changed)
    with FF.session(FF.Plan(before=lambda: FF.failed_most(items))):
        plan = CS.selection_plan(cfg, tree, entry, sel, tier, TG.checks(cfg, tree, entry))
    if not plan.often:
        return {}
    files, extra = len(plan.tests), plan.often["files"]
    kept = files - extra
    text = f"`ddflow ci run` also takes {CS.often_said(cfg, files, extra)}"
    if kept < len(sel.tests):
        text += f"; of the tests the change reaches it runs the nearest {kept}"
    return {"tests": plan.tests[kept:], "kept": kept, **plan.often, "text": text}
