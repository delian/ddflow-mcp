"""Claim guard: the phase integration branch (BR-phase-branch).

A seam registered now, active once BR-phase-branch lands: a phase that owns a `phase/P-x`
branch records it as the item's base; the guard carries that base/branch cut. Returns `None`
until then.
"""

from __future__ import annotations

from ...services.claimguards import ClaimContext, register


def _note_phasebranch(ctx: ClaimContext) -> None:
    """BR-phase-branch: return a `Note` (or a refusal) naming the base/branch, or `None`."""
    return None


register("phasebranch", _note_phasebranch, order=80)
