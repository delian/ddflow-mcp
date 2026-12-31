"""The notes and records a merge makes around its landing: the red-main deferral record, the
post-merge check notice, and the landed-despite-failure note. Split from `merge`, which
re-exports each name."""

from __future__ import annotations

from pathlib import Path

from ...infra import worktree as W
from ...services import ci as CI
from ...services import gates as G
from ...services.gates import deferred_outcome as DO
from ...services.gates import measured as GM
from ...services.gates.status_notes import _uncounted_tests


def _red_proof_deferred(it, proof) -> bool:
    """Whether the red-main proof left the whole suite to the scheduled run and the item's ci gate
    does not say so yet."""
    ci = it.gates.get("ci")
    return (
        getattr(proof, "result", "") == "deferred"
        and not DO.awaits_deferred_run(it)
        # only a ci that ran (passed, or was partial) becomes a deferred partial: an unavailable
        # or skipped one stays what it was, and the request store alone holds the deferral
        and ci is not None
        and ci.outcome in ("passed", "partial")
    )


def _record_red_proof_deferral(log, cfg, repo, it, proof, *, sha: str, say=None) -> None:
    """Make a deferral that only the red-main proof knows durable: the item's ci gate becomes a
    deferred partial, the record the request store is rebuilt from, so a request lost with
    the local store (or a lock timeout) is found again. Never raises: it rides a merge; a record
    that could not be written is said through ``say``, never dropped silently."""
    if getattr(proof, "result", "") == "deferred" and not _red_proof_deferred(it, proof):
        _record_nonci_deferral(
            log, cfg, repo, it, proof, sha, say
        )  # no ci ran: its own durable record
        return
    if not _red_proof_deferred(it, proof):
        return
    try:
        GM.record_measured(
            log, cfg, repo, it, "ci", "partial",
            gates=G.load_gates(repo, cfg), reason=DO.REASON,
            evidence={
                "note": f"red-main proof: {proof.why}",
                "ci_scope": {"scope": "selected", "deferred": True, "red_proof": True},
            },
        )  # fmt: skip
    except (ValueError, OSError, TimeoutError) as err:
        _say_unrecorded(say, it, err)  # the request store still holds it; the merge is the act


def _say_unrecorded(say, it, err) -> None:
    """Say that a red-proof deferral record was not written (when there is someone to say it to)."""
    if say is None:
        return
    try:
        say(
            f"deferred whole-suite run: the durable record for {it.id} was NOT written ({err}); "
            "only the local request store holds it"
        )
    except (OSError, ValueError, TypeError, LookupError, RuntimeError):  # a broken sink
        pass  # a sink that cannot be written to: the merge is the act


def _record_nonci_deferral(log, cfg, repo, it, proof, sha, say=None) -> None:
    """The durable record of a red-proof deferral whose item's ci did not run (absent, skipped,
    unavailable): a `deferred_run` partial the request store is rebuilt from. The ci gate is left
    as it was, since a deferred ci partial there would fabricate a ci result. Never raises."""
    if DO.awaits_red_proof_run(it):
        return
    try:
        GM.record_measured(
            log, cfg, repo, it, DO.RED_PROOF_GATE, "partial",
            gates=G.load_gates(repo, cfg), reason=DO.REASON,
            evidence={"note": f"red-main proof: {proof.why}", "red_proof": True, "sha": sha},
        )  # fmt: skip
    except (ValueError, OSError, TimeoutError) as err:
        _say_unrecorded(say, it, err)  # the request store still holds it; the merge is the act


def _ci_notice(repo: Path, cfg) -> str:
    """The line said before the post-merge check starts: what runs and which knobs bound it."""
    try:
        command, why = CI.main_command(repo, cfg)
        notice = (
            f"post-merge check starting: [ci].on_merge={cfg.ci.on_merge}, at most "
            f"{cfg.ci.timeout_s}s ([ci].timeout_s); a timeout is recorded unavailable, never "
            f"as a failure"
        )
    except Exception:  # a line of progress never stops a merge that has landed
        return "post-merge check starting"
    if not command:
        return f"post-merge check: nothing to run ({why or 'no CI command in this project'})"
    return notice


def _landed_anyway(repo: Path, wt: W.Worktree, landed_before: str, branch_head: str, r) -> str:
    """A note when git reported failure but the merge commit is on the base; else "".

    git can be killed at its timeout AFTER it committed: the post-merge hook, which runs
    inside `git merge`, takes minutes under load. Reporting that as a refusal left the
    merge gate failed for a branch the base already held, and the next `merge` said "no
    commits ahead" (B04bab3d1b3). The base having moved to a head that contains the branch
    is what happened, whatever git's exit status said.
    """
    if not r.attempted:
        return ""
    now = W.rev(repo, wt.base)
    # The head this run tried to land, not the branch ref: an item's tree can be ahead of it.
    contained = (
        bool(branch_head) and W.git(repo, "merge-base", "--is-ancestor", branch_head, wt.base).ok
    )
    if not now or now == landed_before or not contained:
        return ""
    how = "timed out" if r.timed_out else f"exited {r.code}"
    return (
        f"git {how} after the merge commit landed on {wt.base} ({now[:12]}): recorded as "
        f"merged, from what the base holds ({(r.err or r.out or '')[:200]!r})"
    )


def _say_uncounted(say, it) -> dict[str, dict[str, str]]:
    """The gates of the landed item whose tests nobody counted: said as a line of its own, and as
    the field of the answer, gate -> its stages ("" for one without). {} when all were."""
    told = ((gate, _uncounted_tests(rec)) for gate, rec in it.gates.items())
    gates = {gate: where for gate, where in told if where is not None}
    if not gates:
        return {}
    named = [f"{gate}{f' ({where})' if where else ''}" for gate, where in gates.items()]
    say(f"TESTS NOT COUNTED: {', '.join(named)} -- only an exit code says that they passed")
    return {"tests_not_counted": gates}
