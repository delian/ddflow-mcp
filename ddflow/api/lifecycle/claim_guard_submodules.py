"""Claim guard: a lease whose globs cross a git submodule's boundary (CN-submodule-detect).

`[submodules].cross_lease`: `refuse` (default) turns the claim away naming the paired-item
and narrowing calls; `warn` lets it through with a note the claim answer prints as a warning;
`off` checks nothing. A lease wholly inside ONE submodule crosses nothing and is only noted.
"""

from __future__ import annotations

from ...core import outcome as O
from ...core import submodules as CS
from ...services import submodule_text as ST
from ...services import submodules as SS
from ...services.claimguards import ClaimContext, Note, register


def _globs_of(ctx: ClaimContext) -> list[str]:
    it = ctx.st.items.get(ctx.item)
    if ctx.want is not None:
        return list(ctx.want)
    return list(it.globs) if it is not None else []


def _check_submodules(ctx: ClaimContext) -> O.Outcome | Note | None:
    """The refusal (or the note) for a lease whose globs cross a submodule; None if none do."""
    mode = ctx.cfg.submodules.cross_lease
    globs = _globs_of(ctx)
    if mode == "off" or ctx.skip or not globs:
        return None
    subs = SS.detect(ctx.repo)
    if subs is None:  # git could not tell: never read as "no submodules"
        if mode == "refuse":
            return O.refused(
                "item.claimed",
                ST.unknown_refusal(ctx.item, ctx.repo, ST.KNOB_CROSS),
                id=ctx.item,
                alternatives=[],
            )
        return Note(
            "submodules",
            "submodule check not run: git could not list the repository's submodules",
        )
    paths = [s.path for s in subs]
    cross = CS.crossings(globs, paths)
    if cross and mode == "refuse":
        return O.refused(
            "item.claimed",
            ST.cross_refusal(ctx.item, cross),
            id=ctx.item,
            alternatives=[],
            submodules=sorted({c.submodule for c in cross}),
        )
    if cross:
        return Note("submodules", ST.cross_warning(ctx.item, cross))
    wholly = CS.inside(globs, paths)
    return Note("submodules", ST.inside_note(ctx.item, wholly)) if wholly else None


register("submodules", _check_submodules, order=15)
