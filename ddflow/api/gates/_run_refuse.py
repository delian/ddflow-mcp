"""Split from `_run` to keep each module under the size ratchet; `_run` re-exports these names."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from ...core import outcome as O
from ...core import progress as PR
from ...infra import worktree as W
from ...services import gates as G
from ...services.gates import handover as HO
from ...services.gates import running as RUN
from ...services.gates import suite_shape as SS
from ._autosync import before_gate
from ._execute import (  # noqa: F401  (the names this module's callers and tests still read here)
    _MAX_FAILED_IDS_SHOWN,
    _account_flakes,
    _execute,
    _fail_fast,
    _failure_reason,
    _flakes_after_pass,
    _found_text,
    _lease_keeper,
    _note_logged,
    _rerun_failed_tests,
    _superseded_run,
)
from ._tree import _no_tree_reason


def _refuse_repeated_failure(log, cfg, st, item: str, gate: str, cwd) -> O.Outcome | None:
    """`[loops].on_detect = "block"`: a gate that has failed the same way N times is not
    run again on the work that last failed it. Changing the work lifts the refusal --
    the fingerprint is the tree's, so there is no deadlock. Warn mode never gets here."""
    if cfg.loops.on_detect != "block":
        return None

    for f in PR.detect(log.read_all(), st, cfg):
        if f.kind != "repeated_failure" or f.item != item or f.gate != gate:
            continue
        if not G.is_tree(f.tree_sha, cwd):
            return None
        return O.refused(
            "gate.run",
            f"refusing to run {gate!r} again on {item}: it has failed {f.count} times in a "
            f"row with the same output and the work has not changed since.\n"
            f"  {f.render()}\n\nChange the work first (a re-run of the same tree repeats "
            f'the failure), or set [loops].on_detect = "warn".',
            id=item,
            gate=gate,
            looping=[f.__dict__],
        )
    return None


def _expected_s(cfg, gdef) -> int:
    """How long this gate run may take, for its started-marker: the gate's timeout, plus the
    suite-slot wait when the command queues for one, itself or in the `ci run` it nests
    (B-gate-run-marker-omits-suite-wait). An unlimited timeout adds nothing: a queueing run
    is then covered for its wait, one that never queues stays 0, "unknown"."""
    queues = SS._runs_whole_suite(gdef) or SS._runs_nested_ci(gdef.command)
    return RUN.span_s(gdef.timeout_s, cfg.ci.suite_wait_s if queues else 0)


def _mark_or_refuse_twin(repo, item, gate, started_on, expected_s=0):
    """Mark, then look, under one lock: of two runs started together the first to take it
    marks and sees no twin; the second sees the first's marker and refuses.
    Returns ``(marker, None)`` to go on, or ``(None, the refusal)`` for a live twin, or
    ``(None, None)`` when no marker could be written and no twin was seen."""
    marker, twin = RUN.claim_started(repo, item, gate, started_on, expected_s=expected_s)
    if not twin:
        return marker, None
    return None, _twin_refusal(item, gate, started_on, twin)


def _twin_refusal(item, gate, started_on, twin):
    """What a second run of ``gate`` is told while ``twin`` is alive on the same tree."""
    return O.nothing(
        "gate.run",
        f"{gate} is already running on {G.head_of(started_on)} (pid {twin.pid}, since "
        f"{twin.at}); wait for it (`ddflow gate status {item}`) -- a second run would only "
        f"race it for the outcome. A run on a newer commit is allowed.",
        gate=gate,
        outcome="",
        id=item,
    )


def _merged_tree_run(repo: Path, it, cwd: Path | None):
    """A context that yields a scratch checkout of the commit ``it`` merged as, for a command
    gate whose worktree is gone and whose base stands nowhere on the merged tree (B80a4dafd02).

    `merge` removes the worktree, and once the base has moved past the merge no checkout stands
    at the merged tree, so `gate run` had nothing to run and recorded UNAVAILABLE. The merged
    work is still a committed tree at `merged_sha`, so the gate runs there. Yields None when the
    caller has a tree already, or the item is unmerged/a phase/its merged commit is not here --
    then the caller's ordinary no-tree refusal answers instead."""
    if (
        cwd is not None
        or not it.merged_sha
        or it.kind == "phase"
        or it.worktree  # a KEPT tree is a live checkout, judged by the kept-tree rules, not here
        or not W.rev(repo, it.merged_sha)
    ):
        return nullcontext(None)
    return W.scratch_tree(repo, it.merged_sha, detach=True, prefix="ddflow-merged.", quiet=True)


def _resolve_tree(repo, it, item, gate, held, cwd, made, force):
    """(where a command gate runs, else None; the no-tree ``(reason, kept)``, else None).

    ``made`` is the scratch checkout `_merged_tree_run` made of the merged commit, or None;
    without one and without a live tree the gate has nowhere to run, and the no-tree reason
    is returned for `run` to record. A helper so `run` never posts grade-D complexity."""
    if cwd is not None:
        return cwd, None
    if made is not None and made.path is not None:
        return made.path, None
    return None, _no_tree_reason(repo, it, item, gate, held, force)


def _refuse_foreign_tree(repo, it, gdef, cwd) -> O.Outcome | None:
    """Refuse a gate that would run in a tree other than the item's own worktree (B1adf7e7178).

    A gate measures the item's branch whatever the caller's cwd: `item_tree` already names the
    item's worktree, so a tree that is not it (a caller's own checkout) would test another
    commit and make the item look baseline-red. Names the worktree to run from."""
    if cwd is None or gdef.cwd != "worktree" or it.kind == "phase" or not it.worktree:
        return None  # a gate that runs in the primary on purpose is not judged here
    if it.merged_sha:
        return None
    gate = gdef.id
    own = W.load_path(repo, it.worktree)
    if own is not None and Path(cwd).resolve().is_relative_to(own.resolve()):
        return _refuse_off_branch(repo, it, gate, cwd)
    where = own if own is not None else it.worktree
    return O.refused(
        "gate.run",
        f"{gate} for {it.id} would run in {cwd}, which is not its worktree: it would test "
        f"another tree's commit, not the item's branch. Run it from {where} "
        f"(or pass nothing: `gate run` finds that tree itself).",
        id=it.id,
        gate=gate,
        outcome="",
    )


def _refuse_off_branch(repo, it, gate, cwd) -> O.Outcome | None:
    """The item's own tree, but checked out at another commit than its branch (a `checkout main`
    there, a detached HEAD): the gate would test that commit, not the item's work. None when the
    tree is on the branch. A branch that no longer resolves is refused too: it is the state in
    which the tree cannot be on it (fail closed, not "nothing to compare")."""
    if not it.branch:
        return None  # a claim with no branch has nothing to compare
    tip = W.rev(repo, it.branch) or ""
    head = W.rev(cwd, "HEAD") or ""
    if tip and head == tip:
        return None
    if not tip:
        return O.refused(
            "gate.run",
            f"{gate} for {it.id}: its branch {it.branch} does not resolve, so the tree {cwd} "
            f"(at {head[:12]}) cannot be shown to hold the item's work. Restore the branch "
            f"(or rebind the item with `ddflow update --worktree`) and rerun.",
            id=it.id,
            gate=gate,
            outcome="",
        )
    return O.refused(
        "gate.run",
        f"{gate} for {it.id}: the worktree {cwd} is at {head[:12]}, not at the item's branch "
        f"{it.branch} ({tip[:12]}): it would test another commit. Check the branch out there "
        f"(or fix the worktree) and rerun.",
        id=it.id,
        gate=gate,
        outcome="",
    )


def _refuse_live_twin(repo, item, gate, cwd):
    """The refusal for a run of ``gate`` already live on the tree as the caller left it, else None.

    Asked BEFORE the auto-sync: the sync merges main into the lane and so gives the tree a new
    identity, after which the same-commit twin check saw "a run on a newer commit" and let a second
    live run through (B005fb45f81). This read marks nothing; `_start_marker_and_record` still takes
    the one authoritative claim after the sync."""
    if cwd is None:
        return None
    here = G.tree_identity(cwd)
    twin = RUN.live_run(repo, item, gate, here)
    return None if twin is None else _twin_refusal(item, gate, here, twin)


def _refuse_before_start(log, cfg, repo, st, it, gate, agent, cwd, *, synced: bool, gdef):
    """What stops a gate before it starts: a live twin of the run, a sync conflict (`synced`: the
    tree is the item's own live one) or a repeated failure of the same tree; None to go on."""
    foreign = _refuse_foreign_tree(repo, it, gdef, cwd)
    if foreign is not None:  # (an Outcome is falsy when refused: test it against None)
        return foreign
    twin = _refuse_live_twin(repo, it.id, gate, cwd)
    if twin is not None:
        return twin
    synced = synced and not HO.result_pending(
        log, repo, it.id, gate
    )  # a kept result is of this tree
    stop = before_gate(repo, cfg, it, it.id, gate, agent, cwd) if synced else None
    return stop if stop is not None else _refuse_repeated_failure(log, cfg, st, it.id, gate, cwd)
