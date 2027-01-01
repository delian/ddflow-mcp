"""The execution half of `gate run` (split out of `_run.py`, r-small-files)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from ...core import clock
from ...core import outcome as O
from ...infra import worktree as W
from ...services import flakes as FK
from ...services import gates as G
from ...services import leasekeep as LK
from ...services import testselect as TS
from ...services.gates import deferred_outcome as DO
from ...services.gates import handover as HO
from ...services.gates import kill_facts as KF
from ...services.gates import measured as R
from ...services.gates.branch_held import off_branch
from ...services.gates.reviewers import run_watching_git
from ...services.gates.suite_shape import _runs_nested_ci
from ...services.logview import log_view, view_state
from .. import tmp_scope
from .._base import _load
from ..gate_baseline import apply as baseline_apply
from ..gate_baseline_notice import notify as notify_auto
from ._suite_left import _record_full_pass
from ._vet import _anonymous_standards


def _lease_keeper(log, cfg, it) -> Callable[[], None] | None:
    """A callback renewing the caller's lease on `it`, or None if the caller holds none.

    A full test suite outlives a lease (25 minutes against 1800 s on the project this
    was built beside), and over MCP the caller cannot heartbeat while it is blocked in
    the call. Called between polls of the running command, on this thread -- see
    `runner.run_command_gate` for why not a background thread. See `services.leasekeep`.
    """

    return LK.keeper(log, cfg, it)


#: One reading of "stops at its first failure" for every gate path (`-x`, clusters, `--maxfail`).
_fail_fast = TS.fail_fast


def _note_logged(ev: dict[str, Any], n: int | None) -> None:
    """Say in the evidence how many flakes reached the log, or that it could not be written."""
    if n is None:
        ev["flakes_log_error"] = "the flake log could not be written (.ddflow/local/flakes.jsonl)"
    elif n:
        ev["flakes_logged"] = n


def _flakes_after_pass(repo, cfg, it, gate, cwd, ev) -> None:
    """A gate that PASSED on the very tree and command its previous run FAILED on: the
    tests that run named are flakes -- minus those `--rerun-failed` already logged."""
    prior = it.gates.get(gate)
    pev = prior.evidence if prior is not None and prior.outcome == "failed" else {}
    same = pev.get("tree_sha") and pev.get("tree_sha") == ev.get("tree_sha")
    if not (pev.get("failed_tests") and same and pev.get("command") == ev.get("command")):
        return
    logged = (pev.get("rerun") or {}).get("flaked", [])
    n = FK.record(
        repo, [t for t in pev["failed_tests"] if t not in logged], item=it.id, gate=gate,
        commit=W.head_sha(cwd), how="the gate re-run passed on the same tree",
        why=pev.get("failed_reasons"), tails=pev.get("failure_tails"), cfg=cfg,
    )  # fmt: skip
    _note_logged(ev, n)


def _rerun_failed_tests(repo, cfg, it, gate, gdef, cwd, ev, rerun) -> None:
    """`--rerun-failed`: run ONLY the failed tests once more; both outcomes go in ``ev``.

    The gate stays FAILED whatever the rerun says (D-failed-gate-rerun). Tests that passed
    alone are flakes -- all of them when the rerun passed, the ones it did not name when
    it failed on others (never when it stops at its first failure: the rest never ran)."""
    ids = ev.get("failed_tests") or []
    cmd = TS.run_command(gdef.command, ids, cwd) if ids else ""
    if not cmd:
        ev["rerun"] = {
            "outcome": "not run",
            "note": "no failing test id was read from the output" if not ids
            else "the gate's command is not read by a test runner ([test_runner]), so the failed tests cannot be run alone",
        }  # fmt: skip
        return
    outcome, rev = rerun(replace(gdef, command=cmd))
    still = rev.get("failed_tests") or []
    flaked = ids if outcome == "passed" else [t for t in ids if t not in still] if still else []
    if outcome not in ("passed", "failed") or (outcome == "failed" and _fail_fast(gdef.command)):
        flaked = []  # only a rerun that RAN to a verdict (and was not fail-fast) proves a pass
    verdict = "all passed" if outcome == "passed" else outcome
    ev["rerun"] = {
        "command": cmd, "tests": ids, "outcome": outcome, "exit": rev.get("exit"),
        "still_failing": still, "tail": rev.get("tail", "")[-800:], "flaked": flaked,
        "note": f"{len(ids)} failed test(s) run alone once: {verdict}"
        + (f"; {len(flaked)} passed alone -- logged as flakes" if flaked else "")
        + "; the gate stays FAILED -- re-run the gate itself",
    }  # fmt: skip
    n = FK.record(
        repo, flaked, item=it.id, gate=gate, commit=W.head_sha(cwd) if cwd.exists() else "",
        how="the failed tests passed on a rerun", why=ev.get("failed_reasons"),
        tails=ev.get("failure_tails"), cfg=cfg,
    )  # fmt: skip
    _note_logged(ev, n)


def _account_flakes(repo, cfg, it, gate, gdef, cwd, result, ev, rerun, rerun_failed) -> None:
    """Flake bookkeeping for a command gate that just ran; notes it in ``ev``.

    A test that FAILED on a tree and PASSED on the same tree is a flake, and goes to the
    machine-local log (`ddflow tests --flakes`): the gate run again on identical content
    and passed, or ``rerun_failed`` ran the failed tests alone. Neither changes the gate's
    outcome: a failed gate is re-run through ddflow until it passes (D-failed-gate-rerun).
    """
    if result == "passed":
        _flakes_after_pass(repo, cfg, it, gate, cwd, ev)
    elif result == "failed" and rerun_failed:
        _rerun_failed_tests(repo, cfg, it, gate, gdef, cwd, ev, rerun)


def _failure_reason(gdef, result: str, ev: dict[str, Any]) -> str:
    """The reason a command gate's non-pass is recorded with.

    Synthesised from what actually happened. The requirement that a non-pass carries a
    reason exists so a human can act on it; for a command gate the exit code and the
    output tail ARE that reason, and demanding the caller retype them would mean the
    commonest outcome of all -- a failing suite -- could not be recorded at all."""
    reason = ev.get("reason", "")
    if reason or result == "passed":
        return reason
    tail = ev.get("tail", "").strip()
    return f"`{gdef.command}` exited {ev.get('exit')}" + (
        f": {tail.splitlines()[-1][:160]}" if tail else ""
    )


_MAX_FAILED_IDS_SHOWN = 80  #: how many failing test ids a superseded run's refusal names


def _found_text(result: str, ev: dict[str, Any]) -> str:
    """What a finished-but-superseded run found, so its outcome is not lost
    (B267a6b0b5e). The failing test ids are named too: the test ids are not a side
    note, they are what an operator needs to fix, so they survive a supersede the way
    the verdict does (B4ba4673c0a), with a note when there are more."""
    found = [result.upper()]
    body: list[str] = []
    summary = ev.get("summary") or []
    if summary and not isinstance(summary, str):
        body.extend(str(s) for s in summary)
    ids = ev.get("failed_tests") or []
    if ids:
        shown = ", ".join(str(t) for t in ids[:_MAX_FAILED_IDS_SHOWN])
        body.append(
            shown
            if len(ids) <= _MAX_FAILED_IDS_SHOWN
            else f"{shown} (and {len(ids) - _MAX_FAILED_IDS_SHOWN} more)"
        )
    if body:
        found.append("; ".join(body))
    return " ".join(found).strip()


def _superseded_run(
    repo: Path,
    agent: str,
    item: str,
    gate: str,
    started_on: str,
    started_at: str,
    cwd: Path,
    result: str = "",
    ev: dict[str, Any] | None = None,
) -> str:
    """Why a finished run must not be recorded ("" when it may): it began on a commit that
    HEAD, or the gate's recorded outcome, has since moved past (B27a236a534). Recording it
    would put a verdict about old source over one about the new -- a stale FAILED over a
    newer PASSED, which `complete` then refuses. The refusal still says what the run found
    (its verdict and summary lines), so the outcome is not lost (B267a6b0b5e)."""
    _log, _cfg, st = _load(repo, agent)
    it = st.items.get(item)
    rec = it.gates.get(gate) if it else None
    recorded = rec.evidence.get("tree_sha", "") if rec and rec.outcome else ""
    # `merge` removes the item's worktree under a run still going; the commits live on in the
    # repository, so ancestry is asked there (git cannot answer from a missing directory, and
    # "could not tell" keeps the record: Bcf22c7f7c8).
    asked = cwd if cwd.is_dir() else repo
    found = f"; it found {_found_text(result, ev or {})}" if result else ""
    if (
        recorded
        and clock.epoch(rec.at) > clock.epoch(started_at)
        and G.moved_past(started_on, recorded, asked)
    ):
        # Recorded since this run began, on another commit (an amend or a rebase has no
        # ancestry to compare): newer work by construction.
        return (
            f"{gate} ran on {G.head_of(started_on)}, but an outcome for "
            f"{G.head_of(recorded)} was recorded while it ran: its outcome is superseded "
            f"and was not recorded{found}. Re-run `ddflow gate run {item} {gate}` on the current commit."
        )
    for newer, what in (
        (G.tree_identity(cwd), "the tree is now at"),
        (recorded, "a newer outcome is recorded on"),
    ):
        if newer and G.superseded_by(started_on, newer, asked, paths=(it.globs if it else None)):
            return (
                f"{gate} ran on {G.head_of(started_on)}, but {what} {G.head_of(newer)}: "
                f"its outcome is superseded and was not recorded{found}. Re-run `ddflow gate run "
                f"{item} {gate}` on the current commit."
            )
    return ""


def _refresh_local_files(repo, cfg, cwd) -> list[str]:
    """Bring the tree's `[worktree].local_files` up to the primary's before a gate reads them
    (Bd0832afb04: a fixed .roborev.toml never reached live trees, so the standards gate kept
    running the dead route). Only an unedited copy ddflow made is refreshed; the names of
    copies that differ and were kept (edited, or with no copy record) are returned, for the
    evidence."""
    names = list(cfg.worktree.local_files or [])
    if not names or Path(cwd).resolve() == Path(repo).resolve():
        return []
    report = W.copy_local_files_report(Path(repo), Path(cwd), names)
    kept = (W.SKIP_EDITED, W.SKIP_DIFFERS, W.SKIP_FAILED)  # a failed refresh left the old copy
    return sorted(n for n, why in report.items() if why in kept and (Path(cwd) / n).exists())


def _nested_ci_caller_env(gdef, agent: str, caller: str) -> dict[str, str] | None:
    """The resolved no-flag caller for a nested CLI, unless its gate pins an identity."""
    if agent or "DDFLOW_AGENT" in gdef.env or not _runs_nested_ci(gdef.command):
        return None
    return {"DDFLOW_AGENT": caller}


def _record_interrupted_ci(log, cfg, repo, it, ev, reason, *, gates, forced):
    """Record a queued cancellation or keep the latest same-tree CI verdict."""
    started = ev.get("started_tree_sha")
    lines = [line for line in str(ev.get("tail", "")).splitlines() if line.strip()]
    if not started or ev.get("ci_run") or not lines:
        return None
    if lines[-1].strip() != "CI was interrupted before a verdict":
        return None

    def choose():
        current = view_state(log).items.get(it.id)
        prior = current.gates.get("ci") if current is not None else None
        if prior is None or prior.outcome not in ("passed", "failed", "partial"):
            return None
        evidence = dict(prior.evidence or {})
        if evidence.get("tree_sha") != started:
            return None
        note = {"at": clock.now_iso(), "reason": "CI refresh was interrupted before a verdict"}
        evidence["interrupted_refreshes"] = [*(evidence.get("interrupted_refreshes") or []), note]
        return current, prior.outcome, prior.reason, evidence

    try:
        # Choose and record against the same event snapshot. A newer verdict on
        # this tree may have been recorded while the refresh was queued.
        with log_view(), log.decide_then_append(choose) as kept:
            current, outcome, saved_reason, evidence = kept or (it, "unavailable", reason, ev)
            R.record_measured(
                log, cfg, repo, current, "ci", outcome, reason=saved_reason,
                evidence=evidence, gates=gates, forced=forced,
            )  # fmt: skip
    except TimeoutError:
        # When there is no verdict worth keeping, let the normal lock-timeout
        # path retry recording unavailable. Otherwise that retry would replace
        # the same-tree verdict we meant to preserve.
        kept = choose()
        if kept is None:
            raise
        return O.nothing(
            "gate.run",
            "CI refresh cancelled before a verdict; the interruption note could not be confirmed",
            gate="ci",
            outcome=kept[1],
            evidence=ev,
            id=it.id,
        )
    if kept is None:
        return "unavailable", ev, reason
    return O.nothing(
        "gate.run",
        "CI refresh cancelled before a verdict; the earlier verdict stands",
        gate="ci",
        outcome=outcome,
        evidence=ev,
        id=it.id,
    )


def ran_in_evidence(repo, it, cwd) -> dict[str, Any]:
    """Which tree a gate command ran in, against the item's own branch (B1adf7e7178): the
    tree (as the store names it), its HEAD, the item's branch head, and `matches_item`
    (whether the two agree: False when the command ran on some other tree's commit, the
    branch does not resolve or the tree's HEAD cannot be read ("not shown to match"); absent only for an item with no branch to compare). A mismatch is visible on the record, not silent."""
    head = W.rev(cwd, "HEAD") or ""
    out: dict[str, Any] = {"tree": W.store_path(repo, cwd), "head": head}
    branch = getattr(it, "branch", "") or ""
    if branch and not it.merged_sha and it.kind != "phase":
        tip = W.rev(repo, branch) or ""
        out["branch"], out["branch_head"] = branch, tip
        out["matches_item"] = bool(tip) and tip == head  # an unresolved branch is no match
    return out


def _execute(  # noqa: PLR0913 -- everything `run` resolved, handed on whole
    log,
    cfg,
    repo,
    agent,
    it,
    item,
    gate,
    *,
    gdef,
    gates,
    cwd,
    scope,
    forced,
    rerun_failed,
    started_on,
    started_at,
):
    """The started run: the command, its flake accounting and its recorded outcome.
    ``(outcome, evidence, reason)``, or the refusal when the run was superseded. A result a
    newer ddflow must record is handed to it (`services.gates.handover`)."""
    keeper = _lease_keeper(log, cfg, it)
    ran_in = ran_in_evidence(repo, it, cwd)  # taken before the run: a branch moving meanwhile
    edited = _refresh_local_files(repo, cfg, cwd)
    caller = agent or (it.lease.holder if it.lease is not None else log.agent_id)

    def run_resolved(g, where=None, keep_output=None):
        return G.run_command_gate(
            g,
            where or cwd,
            on_tick=keeper,
            tick_s=max(1, cfg.lease.heartbeat_s) if keeper else 0,
            keep_output=keep_output,
            log_host=log.agent_id,
            nested_caller=caller,
            cfg=cfg,
            work=getattr(it, "globs", ()),
            env=_nested_ci_caller_env(g, agent, caller),
        )

    HO.preload()
    if (held := HO.taken_up_result(log, repo, item, gate)) is None:
        with tmp_scope.scope_for(repo, caller):
            result, ev = run_watching_git(
                gdef,
                cwd,
                lambda: run_resolved(gdef, keep_output=G.run_log_writer(repo, item, gate)),
            )
        if scope is not None:
            ev.update(scope.evidence())
        if edited:  # the run read a tool config that no longer matches the primary's
            ev["local_files_differ"] = edited
        ev["started_tree_sha"] = started_on
        ev["ran_in"] = ran_in
        ev.update(KF.child_kill_evidence(cfg, ev))
        HO.keep_result(
            repo, item, gate, log.agent_id, HO.KeptResult(result, ev, started_on, started_at)
        )
    else:
        result, ev, started_on, started_at = held
        ran_in = ev.get("ran_in") or {}
    finished = (log, cfg, repo, agent, it, item, gate, gdef, gates, cwd, scope, forced)
    try:
        done = _record_run(
            *finished, rerun_failed, run_resolved, started_on, started_at, result, ev, ran_in
        )
    except HO.SkewRefused as refused:
        if not (said := HO.recorded_outcome(log, item, gate, started_at, started_on)):
            return HO.hand_over(repo, item, gate, log.agent_id, refused)
        done = said, ev, ev.get("reason", "")  # only what follows the outcome was refused
    HO.drop_result(repo, item, gate, log.agent_id)
    return done


def _record_run(  # noqa: PLR0913, PLR0917 -- what `_execute` holds when the command has ended
    log, cfg, repo, agent, it, item, gate, gdef, gates, cwd, scope, forced, rerun_failed,
    run_resolved, started_on, started_at, result, ev, ran_in,
):  # fmt: skip
    """Judge a finished run and record it."""
    stale = _superseded_run(repo, agent, item, gate, started_on, started_at, cwd, result, ev)
    if stale:
        return O.refused("gate.run", stale, id=item, gate=gate, outcome="", evidence=ev)
    # The tree the command ran in must hold the item's branch (Bci-tested-base).
    if gate == "ci" and result != "unavailable" and "branch_head" in ran_in:
        if why := off_branch(cwd, ran_in["branch"], ran_in["branch_head"], ran_in["head"]):
            result, ev["reason"] = "unavailable", why

    _account_flakes(repo, cfg, it, gate, gdef, cwd, result, ev, run_resolved, rerun_failed)
    result, red = baseline_apply(
        repo, cfg, agent, it, gate, gdef, result, ev, run_resolved, _fail_fast(gdef.command), cwd
    )
    result, left = DO.settle_unit_tests(result, scope, ev)
    reason = "; ".join(filter(None, [red, left])) or _failure_reason(gdef, result, ev)
    if gate == "ci" and result == "unavailable":
        cancelled = _record_interrupted_ci(
            log, cfg, repo, it, ev, reason, gates=gates, forced=forced
        )
        if cancelled is not None:
            return cancelled
    # Unmeasured here: `run_command_gate` measured the tree the command ran on.
    # a standards pass no reviewer stands behind is partial here too (GR-standards-needs-reviewer-family)
    result, reason, _anon = _anonymous_standards(gate, result, reason, ev, "", False, cfg, it)
    measured = (log, cfg, repo, it, gate, result)  # what `record_measured` is told first
    R.record_measured(*measured, evidence=ev, reason=reason, gates=gates, forced=forced)
    _record_full_pass(log, gate, item, result, ev)
    if result == "partial" and ((ev.get("baseline") or {}).get("auto") or {}).get("accepted"):
        notify_auto(repo, agent, item, gate)
    return result, ev, reason
