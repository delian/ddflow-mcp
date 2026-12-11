"""Re-run a failed post-merge check before it blocks a merge (MR-red-confirm-before-enforce).

A red that rests on one failed post-merge check (`ddflow main`, evidence "check") is only
believed once the check fails again on the same commit: it is re-run there, at most
`[merge].red_reconfirm_tries` times for that commit (a count of recorded re-runs, not a clock).
A pass is recorded as a `ci.result` newer than the failure, so the red ends and says why; a
failure confirms it and it keeps blocking. A run that could not happen (unavailable) neither
clears nor confirms: it is reported as `unavailable`, never as a confirmation, and counts against
its own bound of the same size, so a host too loaded to run the check does not spend the real
tries. A red of whole-suite evidence, or a remote one, is not re-run here.

Ports and layers: an api-layer orchestrator. It reuses the existing ports and adds none: the
check runs through `api.ci.recheck_after_merge` (the same `services.ci` runner the post-merge
check uses), git ancestry through `infra.worktree`, the state through `services.mainwatch`,
and every record is a `ci.result` appended to the event log. The re-runs are counted from the
log, so two merges racing on one red may each run it once more: the bound is per recorded
re-run, not a lock (a run is cheap next to the whole-suite proof it can spare).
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
UNAVAILABLE = "unavailable"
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


def _tries(st: Any, sha: str) -> tuple[int, int]:
    """``(conclusive re-runs, re-runs that could not happen)`` recorded for ``sha``."""
    mine = [r for r in st.ci_results if r.get("scope") == RECONFIRM_SCOPE and r.get("sha") == sha]
    could_not = sum(1 for r in mine if r.get("status") == "unavailable")
    return len(mine) - could_not, could_not


def reconfirm(repo: Path, *, branch: str = "", agent: str = "", item: str = "") -> dict[str, Any]:
    """Re-run the failed check of a check-evidence red; ``{}`` when nothing is owed, else
    ``{"status": cleared | confirmed | unavailable | skipped, "sha", "tries", "why"}``. Never raises."""
    _log, cfg, st = _load(repo, agent)
    limit = int(cfg.merge.red_reconfirm_tries)
    if limit <= 0 or cfg.ci.on_merge == "off":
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
    tries, could_not = _tries(st, sha)
    if tries >= limit:
        return _said(
            CONFIRMED,
            sha,
            tries,
            f"failed again in {tries} re-run(s) of {sha[:12]}; the red stands",
        )
    if could_not >= limit:
        return _said(
            UNAVAILABLE, sha, tries,
            f"the check could not be re-run at {sha[:12]} {could_not} time(s) "
            "(tool missing, timeout or host busy): the red stands unverified; run "
            "`ddflow ci run` on it or raise [merge].red_reconfirm_tries",
        )  # fmt: skip
    ran = recheck_after_merge(repo, sha=sha, item=item, agent=agent)
    if not ran:
        return _said(SKIPPED, sha, tries, "no post-merge check to re-run")
    status = ran.get("status")
    why = f": {ran['why']}" if ran.get("why") else ""
    if status == "passed":
        names = ", ".join(state.checks) or "the check"
        return _said(
            CLEARED, sha, tries + 1, f"red not reproduced: {names} passed on re-run at {sha[:12]}"
        )
    if status == "unavailable":
        return _said(
            UNAVAILABLE,
            sha,
            tries,
            f"re-run at {sha[:12]} could not run{why}; the red stands unverified",
        )
    return _said(CONFIRMED, sha, tries + 1, f"re-run at {sha[:12]} {status}{why}")


def _said(status: str, sha: str, tries: int, why: str) -> dict[str, Any]:
    return {"status": status, "sha": sha, "tries": tries, "why": why}
