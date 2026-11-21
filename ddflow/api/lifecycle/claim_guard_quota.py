"""Claim guard: the quota pause (B-quota-pause).

A seam registered now, active once B-quota-pause lands: at a quota's `pause_at` refuse new
work with exit 3 naming `resume_at` (resume is automatic at the window reset). Returns
`None` until then.
"""

from __future__ import annotations

from ...services.claimguards import ClaimContext, register


def _refuse_quota(ctx: ClaimContext) -> None:
    """B-quota-pause: return an `O.Outcome` refusal carrying `resume_at`, or `None` to pass."""
    return None


register("quota", _refuse_quota, order=50)
