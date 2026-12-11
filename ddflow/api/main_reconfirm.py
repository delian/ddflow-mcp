"""Re-run a failed post-merge check before it blocks a merge (MR-red-confirm-before-enforce).

A red that rests on one failed post-merge check (`ddflow main`, evidence "check") is only
believed once the check fails again on the same commit: it is re-run there, at most
`[merge].red_reconfirm_tries` times for that commit (a count of recorded re-runs, not a clock).
A pass is recorded as a `ci.result` newer than the failure, so the red ends and says why; a
failure confirms it and it keeps blocking. A run that could not happen (unavailable) neither
clears nor confirms: it is reported as `unavailable`, never as a confirmation, and counts against
its own bound of the same size, so a host too loaded to run the check does not spend the real
tries. A red of whole-suite evidence, or a remote one, is not re-run here.

Budget: at most `limit` conclusive re-runs and `limit` that could not happen per failing commit,
so at most `2*limit - 1` runs in a row; and, whatever the concurrency, at most `2*limit`
attempts in all: an attempt first appends a reservation (`ci.result`, stage `reconfirm`, status
`reserved`, with a nonce), re-reads the log, and runs only when its reservation ranks inside the
cap among that commit's reservations in log order. Two merges racing on one red therefore cannot
exceed the cap; the loser reports `skipped`.

Ports and layers: an api-layer orchestrator. It reuses the existing ports and adds none: the
check runs through `api.ci.recheck_after_merge` (the same `services.ci` runner the post-merge
check uses), git ancestry through `infra.worktree`, the state through `services.mainwatch`,
and every record is a `ci.result` appended to the event log.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters.entropy import DEFAULT as ENTROPY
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


RESERVE_STAGE = "reconfirm"


def _reserved(repo: Path, agent: str, sha: str, cap: int) -> bool:
    """Append a reservation for one more attempt on ``sha`` and say whether it ranks inside
    ``cap`` among the reservations of that commit, in log order (see the module's Budget)."""
    log, _cfg, _st = _load(repo, agent)
    nonce = ENTROPY.token_hex(16)
    log.append(
        "ci.result",
        "ci",
        {
            "stage": RESERVE_STAGE,
            "status": "reserved",
            "ok": False,
            "sha": sha,
            "scope": RECONFIRM_SCOPE + "-reserve",
            "checks": [{"id": nonce, "ok": False, "detail": "a re-run is about to start"}],
        },
    )
    held = [
        r
        for r in _load(repo, agent)[2].ci_results
        if r.get("stage") == RESERVE_STAGE and r.get("sha") == sha
    ]
    mine = next(
        (i for i, r in enumerate(held) if any(c.get("id") == nonce for c in r.get("checks") or ())),
        len(held),
    )
    return mine < cap


def reconfirm(repo: Path, *, branch: str = "", agent: str = "", item: str = "") -> dict[str, Any]:
    """Re-run the failed check of a check-evidence red; ``{}`` when nothing is owed, else
    ``{"status": cleared | confirmed | unavailable | skipped, "sha", "tries" (conclusive
    re-runs), "could_not" (those that could not happen), "why"}``. Never raises."""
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
            could_not,
        )  # fmt: skip
    if not _reserved(repo, agent, sha, 2 * limit):
        return _said(SKIPPED, sha, tries, f"another merge is already re-running {sha[:12]}")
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
            could_not + 1,
        )
    return _said(CONFIRMED, sha, tries + 1, f"re-run at {sha[:12]} {status}{why}")


def _said(status: str, sha: str, tries: int, why: str, could_not: int = 0) -> dict[str, Any]:
    return {"status": status, "sha": sha, "tries": tries, "could_not": could_not, "why": why}
