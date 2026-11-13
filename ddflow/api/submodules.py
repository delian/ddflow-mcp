"""`ddflow submodules`: the repository's submodules, what an item's globs cross, and which
of its tree's are unusable (CN-submodule-detect). Read-only: nothing is written to the log."""

from __future__ import annotations

from pathlib import Path

from ..core import outcome as O
from ..core import submodules as CS
from ..services import submodule_text as ST
from ..services import submodules as SS
from ._base import _load
from .lifecycle.claim_tree import _recorded_tree


def submodules_view(repo: Path, *, item: str = "", agent: str = "") -> O.Outcome:
    """The submodules of ``repo`` (or of ``item``'s own tree, when it has one), the problems
    of that tree and, for ``item``, the crossings of its globs. Exit 2 when git could not
    list them: "could not tell" is never "no submodules"."""
    _log, _cfg, st = _load(repo, agent)
    it = st.items.get(item) if item else None
    if item and it is None:
        return O.failed("submodules", f"no item {item!r}: `ddflow queue` lists them")
    tree = (_recorded_tree(repo, it) if it is not None else None) or repo
    subs = SS.detect(tree)
    if subs is None:
        return O.nothing(
            "submodules", f"git could not list the submodules of {tree}", text="", submodules=[]
        )
    globs = list(it.lease.globs if it is not None and it.lease else it.globs) if it else []
    cross = CS.crossings(globs, [s.path for s in subs])
    bad = SS.problems(tree, subs)
    return O.ok(
        "submodules",
        text=ST.report(subs, cross, bad, tree, item),
        tree=str(tree),
        submodules=[s.__dict__ for s in subs],
        problems=[p.__dict__ for p in bad],
        crossings=[c.__dict__ for c in cross],
    )
