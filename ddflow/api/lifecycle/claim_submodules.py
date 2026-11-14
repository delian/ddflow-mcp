"""The claim's check of the tree it binds: are its submodules initialised? (CN-submodule-detect)

A fresh worktree holds each submodule as an empty directory, and git run inside one answers
for the PARENT repository. `[submodules].verify_tree`: `refuse` (default) undoes the claim and
names the exact fix; `warn` returns the problems as a warning for the claim answer; `off` is
silent. Runs after the tree is bound, since there is no tree to look at before.
"""

from __future__ import annotations

from pathlib import Path

from ...core import outcome as O
from ...services import submodule_text as ST
from ...services import submodules as SS


def _claim_warnings(notes: list, checked: O.Outcome | str | None) -> list[str]:
    """The submodule sentences for the claim answer's warnings: the cross-lease guard's notes
    and the tree check's warning (a refusal never reaches here)."""
    said = [n.text for n in notes if n.guard == "submodules"]
    return [*said, checked] if isinstance(checked, str) else said


def _tree_check(cfg, item: str, wt) -> O.Outcome | str | None:
    """None when fine or unchecked; a warning sentence; or the refusal (the caller undoes the
    claim). ``wt`` is the bound worktree, None for a claim with no worktree."""
    mode = cfg.submodules.verify_tree
    if mode == "off" or wt is None:
        return None
    tree = Path(wt.path)
    subs = SS.detect(tree)
    if subs is None:  # could not tell: refuse says so, warn says so and goes on
        if mode == "refuse":
            return O.refused(
                "item.claimed",
                ST.unknown_refusal(item, tree, ST.KNOB_TREE),
                id=item,
                alternatives=[],
                path=str(tree),
            )
        return f"submodule check not run in {tree}: git could not list its submodules"
    bad = SS.problems(tree, subs)
    if not bad:
        return None
    if mode == "warn":
        return ST.tree_warning(item, tree, bad)
    return O.refused(
        "item.claimed",
        ST.tree_refusal(item, tree, bad),
        id=item,
        alternatives=[],
        path=str(tree),
        submodules=[p.path for p in bad],
    )
