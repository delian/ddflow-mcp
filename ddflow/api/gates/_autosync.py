"""Auto-sync before a ci / unit_tests gate starts (GM-auto-sync-main, B1c1e1c9213)."""

from __future__ import annotations

from ...core import outcome as O
from ...infra import worktree as W
from ...services import autosync as AS
from ...services import gates as G
from ...services import logblobs as LB
from ..lifecycle.sync import auto_sync


def before_gate(repo, cfg, it, item: str, gate: str, agent: str, cwd) -> O.Outcome | None:
    """Bring the item's own worktree up to its base once, before ``gate`` starts.

    None: carry on (synced, current, switched off, or a failure the knobs let through: the note
    is not lost, the baseline is then measured at the branch's merge-base). An Outcome: the
    refusal, a conflict the user asked to stop on. Never for a gate that is not ci or
    unit_tests, never when one of them has already passed (a pass names a commit), never for a
    tree that is not the item's own worktree."""
    if gate not in AS.GATES or not it.worktree or not AS.wanted(cfg, "gate"):
        return None
    if any(r.outcome == "passed" for g, r in it.gates.items() if g in AS.GATES):
        return None
    if (
        cwd is None
        or not AS.usable(repo, cwd)
        or W.load_path(repo, it.worktree).resolve() != cwd.resolve()
    ):
        return None
    if gate == "unit_tests" and _ci_measured_here(it, cwd):
        return None  # moving the tree now would void the ci this gate reads (B8331722da0)
    out = auto_sync(repo, item, "gate", agent=agent)
    if out is None or not AS.blocks(cfg, out.data.get("status", ""), out.data.get("aborted", True)):
        return None
    return O.refused(
        "gate.run",
        f"auto-sync stopped {gate}: {out.reason or out.data.get('text', '')} Resolve it "
        f"(`ddflow sync {item}`) or set worktree.auto_sync_refuse_on_conflict = false.",
        gate=gate,
        outcome="",
        id=item,
        sync=out.data,
    )


def _ci_measured_here(it, cwd) -> bool:
    """Is the item's ci outcome (passed, or a partial that only main's own red broke) recorded for
    exactly the tree ``cwd`` holds now? The next gate reads it, so the tree stays as measured."""
    rec = it.gates.get("ci")
    if rec is None or rec.outcome not in ("passed", "partial"):
        return False
    measured = str(LB.full(rec.evidence or {}).get("tree_sha", ""))
    here = G.tree_identity(cwd)
    return (
        bool(measured)
        and measured.split("+", maxsplit=1)[0] == here.split("+")[0]
        and "+clean" in measured
    )
