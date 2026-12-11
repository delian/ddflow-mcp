"""What `merge` does about a red working branch (DX-main-red-state).

Part of `ddflow.api.lifecycle`; the state is `services/mainwatch.py` and the standalone run
`promiscuous` lands by is `services/red_proof.py`."""

from __future__ import annotations

from pathlib import Path

from ...core import outcome as O
from ...services import changes as CH
from ...services import leasekeep as LK
from ...services import mainwatch as MW
from ...services import red_proof as RP
from ...services.gates import runner as G
from .._base import _load
from ..main_reconfirm import reconfirm
from ..main_state import file_red

#: What may have moved on the target between the run and the landing: ddflow's own log.
_LOG_PATHS = (".ddflow/events/", ".ddflow/blobs/")


def _refused(item: str, why: str, proof: RP.Proof | None = None) -> O.Outcome:
    extra = {"red_proof": proof.evidence()} if proof is not None else {}
    return O.refused("worktree.merged", why, id=item, sha="", dirty=[], **extra)


def _reconfirmed(repo: Path, cfg, st, agent: str, say, *, branch: str, item: str):
    """Before a red is enforced, re-run the failed post-merge check it rests on
    (MR-red-confirm-before-enforce): ``(log, cfg, st)`` re-read when a re-run was recorded, so
    a red that did not reproduce is no longer one; the line says what was found."""
    if cfg.merge.when_main_red == "allow" or cfg.merge.red_reconfirm_tries <= 0:
        return None
    got = reconfirm(repo, branch=branch, agent=agent, item=item)
    if got and say:
        say(
            f"red re-check at {got['sha'][:12]} ({got['status']}, try {got['tries']}): {got['why']}"
        )
    return _load(repo, agent)  # fresh either way: a racing merge may have cleared the red


def _main_red_gate(
    repo: Path, cfg, st, item: str, target: str, say, agent: str = ""
) -> O.Outcome | None:
    """The refusal `hold` makes of a merge that does not fix a red working branch, else None
    (a warning goes to ``say``). Asked before any git action. A remote-only red has no fix
    task until filed here, so it is filed before the verdict. Nobody forces past a hold.
    """
    if cfg.merge.when_main_red == "promiscuous" or cfg.merge.when_main_red not in MW.WHEN_MAIN_RED:
        return None
    again = _reconfirmed(repo, cfg, st, agent, say, branch=target, item=item)
    if again:
        _log, cfg, st = again
    state = MW.current(repo, cfg, st, branch=target)
    if (
        state.red
        and state.evidence == "check"
        and file_red(repo, agent=agent, branch=target)["bugs"]
    ):
        _log, cfg, st = _load(repo, agent)
    got = RP.judge(repo, cfg, st, item, branch=target)
    if got.evidence and say:
        say(got.evidence)
    return _refused(item, got.refusal) if got.refusal else None


def _proof_gate(
    repo: Path, cfg, log, st, it, item: str, base: str, source_sha: str, say
) -> tuple[RP.Proof | None, O.Outcome | None]:
    """`promiscuous` for the commit about to land: ``(the run, the refusal)``; both None when
    no run was needed (another mode, a branch that is not red, the red's own fix)."""
    if cfg.merge.when_main_red != "promiscuous":
        return None, None
    again = _reconfirmed(repo, cfg, st, log.agent_id, say, branch=base, item=item)
    if again:
        log, cfg, st = again
    state = MW.current(repo, cfg, st, branch=base)
    if state.red and not MW.fixes_main(state, item) and say:
        say(f"{state.line()}: running the tests of {item} standalone ...")
    tick_s = max(1, cfg.lease.heartbeat_s)  # the run renews the caller's lease this often
    got = RP.judge(
        repo,
        cfg,
        st,
        item,
        branch=base,
        source_sha=source_sha,
        keep_output=G.run_log_writer(repo, item, RP.GATE_ID),
        tick=LK.ticker(log, cfg, it, tick_s),
        tick_s=tick_s,
    )
    if got.evidence and say:
        say(got.evidence)
    return got.proof, _refused(item, got.refusal, got.proof) if got.refusal else None


def _target_moved(
    repo: Path, item: str, base: str, proof: RP.Proof, target_sha: str
) -> O.Outcome | None:
    """Validate the captured target commit against the proof, allowing committed log changes."""
    moved = (
        CH.changed_paths(repo, proof.target_sha, tip=target_sha, include=("committed",), fork=False)
        if target_sha
        else None
    )
    if moved is not None and all(p.startswith(_LOG_PATHS) for p in moved):
        return None
    return _refused(
        item,
        f"cannot merge {item}: {base} moved during the standalone run, so what would land is "
        "not what was run; run `ddflow merge` again ([merge].when_main_red = promiscuous)",
        proof,
    )


def _with_main_bug(ci_after: dict, repo: Path, cfg, agent: str) -> dict:
    """The post-merge check's answer plus the bug a red whole-suite record of main is owed:
    once while it is open, none when main is not red from a new failing id. Not asked when
    `[ci].on_merge` is off (the operator turned the post-merge watch off)."""
    if cfg.ci.on_merge == "off":
        return ci_after
    red = file_red(repo, agent=agent)
    if not red["bugs"]:
        return ci_after
    return {
        "status": "nothing to check",  # no CI command ran; the human view names the status
        **ci_after,
        "bugs": [*ci_after.get("bugs", []), *red["bugs"]],
        "fix_tasks": {**ci_after.get("fix_tasks", {}), **red["fix_tasks"]},
    }
