"""Re-run a failed post-merge check before it blocks a merge (MR-red-confirm-before-enforce).

A red that rests on one failed post-merge check (`ddflow main`, evidence "check") is only
believed once the check fails again on the same commit: it is re-run there, at most
`[merge].red_reconfirm_tries` times for that commit (a count of recorded re-runs, not a clock).
A pass is recorded as a `ci.result` newer than the failure, so the red ends and says why; a
failure confirms it and it keeps blocking; a run that could not happen (unavailable) neither
clears nor confirms and counts as a try. A red of whole-suite evidence, or a remote one, is
not re-run here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..infra import worktree as W
from ..services import ci as CI
from ..services import mainwatch as MW
from ._base import _load
from .ci import RECONFIRM_SCOPE, recheck_after_merge

SKIPPED = "skipped"
CLEARED = "cleared"
CONFIRMED = "confirmed"


def _failed_record(repo: Path, st: Any, head: str) -> dict[str, Any] | None:
    """The newest local post-merge result of the branch ending at ``head``, when it failed."""
    for rec in reversed(st.ci_results):
        sha = str(rec.get("sha") or "")
        if rec.get("stage") not in MW.MAIN_STAGES or rec.get("status") == "unavailable":
            continue
        if rec.get("stage") == "github" or not sha:
            continue
        if sha != head and not W.git(repo, "merge-base", "--is-ancestor", sha, head).ok:
            continue  # another branch's result
        return None if rec.get("ok") else rec
    return None


def _tries(st: Any, sha: str) -> int:
    return sum(
        1 for r in st.ci_results if r.get("scope") == RECONFIRM_SCOPE and r.get("sha") == sha
    )


def reconfirm(repo: Path, *, branch: str = "", agent: str = "", item: str = "") -> dict[str, Any]:
    """Re-run the failed check of a check-evidence red; ``{}`` when nothing is owed, else
    ``{"status": cleared | confirmed | skipped, "sha", "tries", "why"}``. Never raises."""
    _log, cfg, st = _load(repo, agent)
    limit = int(cfg.merge.red_reconfirm_tries)
    if limit <= 0:
        return {}
    state = MW.current(repo, cfg, st, branch=branch, live_remote=False)
    if not (state.red and state.evidence == "check") or any(
        c.startswith(CI.REMOTE_CHECK) for c in state.checks
    ):
        return {}
    rec = _failed_record(repo, st, state.head)
    if rec is None:
        return {}
    sha = str(rec["sha"])
    tries = _tries(st, sha)
    if tries >= limit:
        return {
            "status": CONFIRMED,
            "sha": sha,
            "tries": tries,
            "why": f"failed again in {tries} re-run(s) of {sha[:12]}; the red stands",
        }
    ran = recheck_after_merge(repo, sha=sha, item=item, agent=agent)
    if not ran:
        return {"status": SKIPPED, "sha": sha, "tries": tries, "why": "no post-merge check to re-run"}
    if ran.get("status") == "passed":
        return {
            "status": CLEARED,
            "sha": sha,
            "tries": tries + 1,
            "why": f"red not reproduced: {', '.join(state.checks) or 'the check'} passed on "
            f"re-run at {sha[:12]}",
        }
    return {
        "status": CONFIRMED,
        "sha": sha,
        "tries": tries + 1,
        "why": f"re-run at {sha[:12]} {ran.get('status', 'did not pass')}"
        + (f": {ran['why']}" if ran.get("why") else ""),
    }
