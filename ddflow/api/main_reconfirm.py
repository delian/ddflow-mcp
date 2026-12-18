"""Re-run a failed post-merge check before it blocks a merge (MR-red-confirm-before-enforce).

A red that rests on one failed post-merge check (`ddflow main`, evidence "check") is only
believed once the check fails again on the same commit: it is re-run there, at most
`[merge].red_reconfirm_tries` times for that commit (a count of recorded attempts, not a clock).
A pass is recorded as a `ci.result` newer than the failure, so the red ends and says why; a
failure confirms it and it keeps blocking. A run that could not happen (unavailable) neither
clears nor confirms: it is reported as `unavailable`, never as a confirmation, and counts against
its own bound of the same size, so a host too loaded to run the check does not spend the real
tries. A red of whole-suite evidence, or a remote one, is not re-run here.

Budget: at most `limit` re-runs that reach a verdict (pass or fail) and, apart from them, at
most `limit` that could not happen, per failing commit. An attempt is claimed atomically: under
the events lock it counts that commit's recorded reservations (`ci.result`, stage `reconfirm`,
status `reserved`, with a nonce), appends its own only when verdict-bound reservations (finished
with a verdict, or still running) are below `limit`, then runs outside the lock and appends a
`released` record naming how it ended. Two merges racing on one red can therefore never run more
than `limit` verdict-bound re-runs; the loser reports `skipped`. A re-run that dies before
releasing stays counted as running until `2 * limit + 1` later claims have waited on it; it is
then written off as abandoned (recorded, in neither bound) and the next claim runs.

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
from ..services.logview import transaction_state
from ._base import _load, _load_fresh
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


RESERVE_STAGE = "reconfirm"
_RESERVED, _RELEASED, _WAITED = "reserved", "released", "waited"


def _counts(st: Any, sha: str) -> tuple[int, int, int, list[str], dict[str, int]]:
    """``(verdict-bound, could not run, still running, their nonces, waits)`` recorded for
    ``sha``: a verdict-bound attempt is one that finished with a verdict or has not released yet;
    a wait is a claim refused while that re-run was still running; waits are counted per
    pending re-run, so writing one off never ages the next."""
    waits: dict[str, int] = {}
    abandoned: set[str] = set()
    reserved: set[str] = set()
    unavailable: set[str] = set()
    released: set[str] = set()
    for r in st.ci_results:
        if r.get("stage") != RESERVE_STAGE or r.get("sha") != sha:
            continue
        ids = {str(c.get("id")) for c in r.get("checks") or () if isinstance(c, dict)}
        if r.get("status") == _WAITED:
            for one in ids:
                waits[one] = waits.get(one, 0) + 1
        elif r.get("status") == _RESERVED:
            reserved |= ids
        elif r.get("status") == _RELEASED:
            released |= ids
            if r.get("scope") == "reconfirm-unavailable":
                unavailable |= ids
            elif r.get("scope") == "reconfirm-abandoned":
                abandoned |= ids
    pending = sorted(reserved - released)
    return (
        len(reserved - unavailable - abandoned),
        len(unavailable & reserved),
        len(pending),
        pending,
        waits,
    )


def _record(log: Any, sha: str, status: str, nonce: str, scope: str) -> None:
    log.append(
        "ci.result",
        "ci",
        {
            "stage": RESERVE_STAGE,
            "status": status,
            "ok": False,
            "sha": sha,
            "scope": scope,
            "checks": [
                {"id": one, "ok": False, "detail": f"a re-run was {status}"}
                for one in nonce.split(",")
            ],
        },
    )


def _claim(repo: Path, agent: str, sha: str, limit: int) -> tuple[str, int, int, int]:
    """Claim one attempt on ``sha`` under the events lock: ``(nonce, verdict-bound, could-not,
    running)`` with an empty nonce when the budget is used (the counts are then what was found).

    A re-run that never released (its process died) would hold the budget forever, so it is
    written off (counted in neither bound, recorded as abandoned) once `2 * limit + 1` later claims have
    waited on it: a count, not a clock, and recorded."""
    log, _cfg, _st = _load(repo, agent)
    with transaction_state(log):
        st = _load_fresh(repo, agent)[2]  # read INSIDE the lock: every claim so far is in it
        bound, could_not, running, pending, waits = _counts(st, sha)
        stale_ones = [n for n in pending if waits.get(n, 0) >= 2 * limit + 1]
        if stale_ones:
            for stale in stale_ones:
                _record(log, sha, _RELEASED, stale, "reconfirm-abandoned")
            bound, could_not, running, pending, waits = _counts(_load_fresh(repo, agent)[2], sha)
        if bound >= limit or could_not >= limit:
            if running:
                _record(log, sha, _WAITED, ",".join(pending), "reconfirm-wait")
            return "", bound, could_not, running
        nonce = ENTROPY.token_hex(16)
        _record(log, sha, _RESERVED, nonce, RECONFIRM_SCOPE + "-reserve")
        return nonce, bound, could_not, running


def reconfirm(repo: Path, *, branch: str = "", agent: str = "", item: str = "") -> dict[str, Any]:
    """Re-run the failed check of a check-evidence red; ``{}`` when nothing is owed, else
    ``{"status": cleared | confirmed | unavailable | skipped, "sha", "tries" (re-runs that reached
    a verdict, including this one), "could_not" (those that could not happen), "why"}``.
    Never raises."""
    log, cfg, st = _load(repo, agent)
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
    nonce, bound, could_not, running = _claim(repo, agent, sha, limit)
    if (
        not nonce
        and not running
        and not MW.current(
            repo, cfg, _load_fresh(repo, agent)[2], branch=branch, live_remote=False
        ).red
    ):
        return {}  # a racing merge's re-run cleared it while this one waited its turn
    if not nonce:
        if could_not >= limit:
            why = (
                f"the check could not be re-run at {sha[:12]} {could_not} time(s) "
                "(tool missing, timeout or host busy): the red stands unverified; run "
                "`ddflow ci run` on it or raise [merge].red_reconfirm_tries"
            )
            return _said(UNAVAILABLE, sha, bound - running, why, could_not)
        why = f"re-run(s) of {sha[:12]} used or running ({bound} of {limit}); the red stands"
        return _said(SKIPPED if running else CONFIRMED, sha, bound - running, why, could_not)
    ran = recheck_after_merge(repo, sha=sha, item=item, agent=agent)
    status = (ran or {}).get("status")
    scope = "reconfirm-unavailable" if (not ran or status == "unavailable") else "reconfirm-done"
    _record(log, sha, _RELEASED, nonce, scope)
    return _verdict(ran, state.checks, sha, bound - running, could_not)


def _verdict(
    ran: dict[str, Any], checks: Any, sha: str, bound: int, could_not: int
) -> dict[str, Any]:
    """What one finished re-run (``ran``: `recheck_after_merge`'s answer) says."""
    if not ran:
        return _said(SKIPPED, sha, bound, "no post-merge check to re-run", could_not + 1)
    status = ran.get("status")
    why = f": {ran['why']}" if ran.get("why") else ""
    if status == "passed":
        names = ", ".join(checks) or "the check"
        return _said(
            CLEARED, sha, bound + 1, f"red not reproduced: {names} passed on re-run at {sha[:12]}",
            could_not,
        )  # fmt: skip
    if status == "unavailable":
        return _said(
            UNAVAILABLE, sha, bound,
            f"re-run at {sha[:12]} could not run{why}; the red stands unverified", could_not + 1,
        )  # fmt: skip
    return _said(CONFIRMED, sha, bound + 1, f"re-run at {sha[:12]} {status}{why}", could_not)


def _said(status: str, sha: str, tries: int, why: str, could_not: int = 0) -> dict[str, Any]:
    return {"status": status, "sha": sha, "tries": tries, "could_not": could_not, "why": why}
