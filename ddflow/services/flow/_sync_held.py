"""Split from `_sync` to keep each module under the size ratchet; `_sync` re-exports these names."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...config import Config
from ...core import pr_approvers as PA
from ...core.model import Item
from ...infra import forge as FG
from ...infra import proc as P
from ...infra import worktree as W
from ...infra.log import EventLog
from .. import red_proof as RP
from ..gates import runner as GL
from ._core import _state
from ._report import Change, SyncReport


def _base_off_proof(
    it: Item, info: FG.PRInfo, proved: dict[str, str], base_before: str, rep: SyncReport
) -> bool:
    """True (the request reported waiting) when the base tip read right before the forge call
    is not the tip the standalone proof ran on (moved, or unreadable)."""
    tip = proved.get("tip", "")
    if not tip or base_before == tip:
        return False
    row = _waiting(it.id, info)
    why = (
        f"{info.base} is not at {tip[:12]}, where {info.head_sha[:12]} passed standalone "
        "(moved, or unreadable); it is run again at the next sync"
    )
    row["note"] = "; ".join(x for x in (row.get("note", ""), why) if x)
    rep.waiting.append(row)
    return True


def _held_for_a_person(cfg: Config, it: Item, info: FG.PRInfo, rep: SyncReport) -> bool:
    """SH-bot-approval-guard: True (and the request reported waiting, saying why) when the
    forge says "approved" but not by a person -- only a bot, the author, ddflow's own
    login, nobody on `[flow].pr_approvers`, or nobody the forge could name."""
    person = PA.judge(
        [(a.login, a.kind, a.at) for a in info.approvals],
        author=info.author,
        viewer=info.viewer,
        allowed=cfg.flow.pr_approvers,
        known=info.approvals_known,
        head_at=info.head_at,
        note=info.approvals_note,
    )
    if person.ok:
        return False
    row = _waiting(it.id, info)
    row["note"] = "; ".join(x for x in (row.get("note", ""), person.reason) if x)
    if cfg.flow.pr_bot_approvals == "signal" and person.bots:
        row["bot_approvals"] = list(person.bots)
    rep.waiting.append(row)
    return True


def _held_back(
    repo: Path,
    cfg: Config,
    log: EventLog,
    forge: FG.Forge,
    it: Item,
    info: FG.PRInfo,
    rep: SyncReport,
    proved: dict[str, str],
) -> bool:
    """May ddflow not ask the forge to merge now: no person approved, or the base is red."""
    if _held_for_a_person(cfg, it, info, rep) or _held_for_red(
        repo, cfg, log, forge, it, info, rep, proved
    ):
        return True
    # The last read before the forge call is also the last chance to refuse (and where a
    # rebase's commits will start).
    proved["base_before"] = _remote_tip(repo, cfg, info.base)
    return _base_off_proof(it, info, proved, proved["base_before"], rep)


def _held_for_red(
    repo: Path,
    cfg: Config,
    log: EventLog,
    forge: FG.Forge,
    it: Item,
    info: FG.PRInfo,
    rep: SyncReport,
    proved: dict[str, str] | None = None,
) -> bool:
    """True (and the request reported waiting, saying why) while the base is red under ``hold``
    or the head the forge would merge has not passed standalone (``promiscuous``).
    Asked right before ddflow's own `forge.merge`, so a newer head or newly-red base is caught."""
    if cfg.merge.when_main_red not in ("hold", "promiscuous"):
        return False
    if cfg.merge.when_main_red == "promiscuous":
        W.fetch(repo, cfg.flow.remote, it.branch)
    reason, proof = RP.forge_merge_hold(
        repo,
        cfg,
        _state(log),
        it.id,
        base=info.base,
        head_sha=info.head_sha,
        tip=lambda: _remote_tip(repo, cfg, info.base),
        keep_output=GL.run_log_writer(repo, it.id, RP.GATE_ID),
        queued=lambda: forge.base_queued(info.base),
    )
    if proof is not None:
        rep.changes.append(Change(it.id, "red_proof", proof.text(), info.url))
    if not reason and proof is not None and proof.ok:
        # The forge binds the head, not the base: the proof stands for the tip it ran on.
        # Read once more right before the forge merges, so only the forge's own latency is
        # left of the window; a base that moved is proved again at the next sync.
        now = _remote_tip(repo, cfg, info.base)
        if now != proof.target_sha:
            reason = (
                f"{info.base} moved from {proof.target_sha[:12]} (where {info.head_sha[:12]} "
                "passed standalone) before the forge merge; it is run again at the next sync"
            )
    if not reason:
        if proof is not None and proved is not None:
            proved["tip"] = proof.target_sha
        return False
    row = _waiting(it.id, info)
    row["note"] = "; ".join(x for x in (row.get("note", ""), reason) if x)
    rep.waiting.append(row)
    return True


def _remote_tip(repo: Path, cfg: Config, branch: str) -> str:
    """The remote's current tip of ``branch`` ("" when it cannot be read).

    Asked of the remote itself (`ls-remote`): it needs no remote-tracking ref (a
    single-branch clone or an odd refspec has none) and no shared FETCH_HEAD (parallel
    worktrees fetch concurrently). The fetch is only to have the objects. This is a snapshot
    taken BEFORE the forge merges, which is all `_rebase_start` asks of it: it checks the
    range by count and by the change itself, so a tip that moved (or an unreadable one)
    makes that proof decline (the change-itself proof may still hold); only when both
    decline does the old first parent stand, as before B178.
    """
    remote = cfg.flow.remote
    try:
        asked = W.git(repo, "ls-remote", remote, f"refs/heads/{branch}", timeout=60)
    except P.TimeoutExpired:
        return ""
    tip = asked.out.split()[0] if asked.ok and asked.out else ""
    if not tip or not W.fetch(repo, remote, branch).ok:
        return ""
    return tip if W.rev(repo, tip) else ""


def _waiting(item: str, info: FG.PRInfo) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": item,
        "url": info.url,
        "review": info.review,
        "checks": info.checks,
        "base": info.base,
    }
    if info.queue:
        row.update(queued=True, queue_position=info.queue_position, queue_state=info.queue_state)
    if not info.queue_known:
        row["note"] = (
            "the merge queue could not be read, so ddflow will not merge this until it can "
            "(a second `gh pr merge` on a queued request is a second enqueue)"
        )
    return row
