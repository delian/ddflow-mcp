"""The run half of the gate pipeline: execute a command gate and record what it said.

``run`` plus the flake accounting, superseded-run and started-marker machinery around it.
"""

from __future__ import annotations

import contextlib
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any

from ...adapters import notify as N
from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.entropy import DEFAULT as ENTROPY
from ...adapters.env import DEFAULT as ENV
from ...core import clock
from ...core import outcome as O
from ...core import progress as PR
from ...core.model import GateOutcome
from ...infra import worktree as W
from ...services import flakes as FK
from ...services import gates as G
from ...services import suitelock as SL
from ...services import testscope as TSC
from ...services.gates import deferred_outcome as DO
from ...services.gates import handrecord as HR
from ...services.gates import kill_facts as KF
from ...services.gates import measured as R
from ...services.gates import running as RUN
from ...services.gates import skip_followup as SF
from ...services.identity import agent_marker
from .._base import _load
from ..gate_guard import guard_record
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
from ._query import _order_gate, _recorded_since, _resolve
from ._tree import _no_tree_reason, _where_to_run, item_tree
from ._vet import (
    Evidence,
    _agent_skip_refusal,
    _docs_gate_export,
    _evidence_fields,
    _has_research_note,
    _implement_without_commits,
    _not_gated_skip_note,
    _override_gate,
    _roborev_reviewer,
    _vet_claims,
)

#: A command gate's outcome -> the exit code the caller sees. `unavailable` and `partial`
#: are 2: the gate could not report, which is not a pass and not a failure of the work.
OUTCOME_EXIT = {o.value: o.exit for o in GateOutcome}

#: How many additional times recording a gate outcome is retried after the event-log lock
#: times out, and the pause between attempts. Each attempt already waited the lock's own
#: timeout, so these ride out a transient heartbeat holder without ever re-running the gate
#: command (B054959b3c4).
_RECORD_LOCK_RETRIES = 3
_RECORD_LOCK_RETRY_S = 2.0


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
    stop = before_gate(repo, cfg, it, it.id, gate, agent, cwd) if synced else None
    return stop if stop is not None else _refuse_repeated_failure(log, cfg, st, it.id, gate, cwd)


#: The extra wall seconds `run` keeps re-trying the events.lock to record a run's start
#: (the `gate.started` append) after one `[lease].acquire_timeout_s` acquire timed out: a
#: heartbeat of another lane that holds the lock past one acquire window on a loaded host
#: must not kill a long run before its command starts (B-gate-run-dies-on-events-lock).
#: Each retry is a new acquire attempt, announced on stderr. 0 gives up after the first
#: timeout with a clean result instead of a raw traceback.
_GATE_START_LOCK_RETRY_S = 300.0


def _notice(text: str) -> None:
    """A live diagnostic for the person at the terminal, through the human-channel port."""
    N.TerminalChannel(person="", attempts=1, timeout_s=0.0).notify(text, N.WARNING)


def _record_gate_started(log, item, gate, forced) -> str | None:
    """Append `gate.started`, re-trying while the events.lock is held by another lane past
    one acquire window. Returns None once it is recorded, else a non-empty reason to stop
    cleanly: a run must not die with a raw `TimeoutError` before its command starts
    (B-gate-run-dies-on-events-lock)."""
    deadline = CLOCK.monotonic() + _GATE_START_LOCK_RETRY_S
    while True:
        try:
            log.append("gate.started", item, {"gate": gate, **({"forced": True} if forced else {})})
            return None
        except TimeoutError as exc:
            remaining = deadline - CLOCK.monotonic()
            if remaining <= 0:
                return str(exc) or "the events.lock stayed held past the retry bound"
            _notice(f"ddflow gate run: waiting to record the run start -- {exc}; retrying")
            CLOCK.sleep(min(5.0, remaining))
            if CLOCK.monotonic() >= deadline:
                return "the events.lock stayed held past the retry bound"


def _start_marker_and_record(repo, item, gate, started_on, log, forced, expected_s):
    """(marker, refusal): mark the twin marker, then record `gate.started`, retrying the
    events.lock. Returns ``(marker, None)`` to go on, or ``(None, the refusal)`` for a live
    twin or a start that could not be recorded after the retry (B-gate-run-dies-on-events-lock).
    One branch in `run` either way, so `run` keeps its complexity budget."""
    marker, twin_refusal = _mark_or_refuse_twin(repo, item, gate, started_on, expected_s)
    if twin_refusal is not None:
        return None, twin_refusal
    refused = _record_gate_started(log, item, gate, forced)
    if refused is not None:
        RUN.clear_started(marker)  # a run that never started leaves no twin marker behind
        return None, O.nothing(
            "gate.run",
            f"the run could not record its start: {refused}",
            gate=gate,
            outcome="",
            evidence={"reason": refused},
            id=item,
        )
    return marker, None


def run(
    repo: Path,
    item: str,
    gate: str,
    *,
    agent: str = "",
    called_from: Path | None = None,
    rerun_failed: bool = False,
    force: bool = False,
    reason: str = "",
    timeout_s: int | None = None,
    full: bool = False,
) -> O.Outcome:
    """Execute a command gate and record what it said.

    ``timeout_s`` (None: as declared; else 1..max) replaces the gate's own timeout for THIS run, and the ci budget inside
    it, up to ``[gates].max_run_timeout_s``: nobody edits the shared local config to get a
    longer run on a loaded host.

    Refuses a human gate (nothing to run) and an agent gate (ddflow cannot perform it)
    with exit 2 and the instruction, rather than pretending to have run something.

    A worktree gate runs where the item's work is (`item_tree`).
    """

    resolved = _resolve(repo, item, gate, agent, timeout_s, full)
    if isinstance(resolved, O.Outcome):
        return resolved
    log, cfg, st, it, gdef, gates = resolved

    ordered = _order_gate(log, cfg, st, item, gate, recording=False, defs=gates, repo=repo)
    if isinstance(ordered, O.Outcome):
        return ordered

    if gdef.is_human_gate:
        return O.nothing(
            "gate.run",
            f"gate {gate!r} is a HUMAN-APPROVAL gate. It is not something you can run or "
            f"record — it is where the operator decides whether this work should proceed, "
            f"before the compute is spent.\n\n{gdef.prompt}\n\n"
            f"Show them what you are proposing, then ask them to run:\n"
            f"  ddflow approve {item} {gate}\n"
            f"  ddflow approve {item} {gate} --reject --reason '...'\n\n"
            f"There is deliberately no MCP tool for this.",
            id=item,
            gate=gate,
            outcome="",
        )
    if not gdef.is_command_gate:
        return O.nothing(
            "gate.run",
            f"gate {gate!r} is an AGENT gate — ddflow cannot perform it.\n\n{gdef.prompt}\n\n"
            f"When done: ddflow gate record {item} {gate} --outcome passed "
            f"--evidence '<what you ran / what it said>'",
            id=item,
            gate=gate,
            outcome="",
        )

    # Before anything is written, `gate.started` and the `unavailable` below included: bob,
    # who has no tree for alice's item, wrote `unavailable` over her recorded pass (B90b43dd2d8).
    refusal, forced_by = guard_record(
        log, cfg, st, it, force=force, reason=reason, what=f"running {gate}", gate=gate
    )
    if refusal:
        return O.refused("gate.run", refusal, id=item, gate=gate, outcome="")
    forced = bool(forced_by)

    cwd, held = _where_to_run(repo, cfg, st, it, gdef, called_from)
    with _merged_tree_run(repo, it, cwd) as made:
        cwd, no_tree = _resolve_tree(repo, it, item, gate, held, cwd, made, force)
        if cwd is None:
            reason, kept = no_tree
            if not kept:
                R.record_measured(
                    log,
                    cfg,
                    repo,
                    it,
                    gate,
                    "unavailable",
                    reason=reason,
                    gates=gates,
                    forced=forced,
                )
            return O.nothing(
                "gate.run",
                reason,
                gate=gate,
                outcome=kept or "unavailable",
                evidence={"reason": reason},
                id=item,
            )
        refused = _refuse_before_start(
            log, cfg, repo, st, it, gate, agent, cwd, synced=made is None, gdef=gdef
        )
        if refused is not None:  # an Outcome is falsy when it is not ok
            return refused
        scope, gdef, covered = _scoped(log, cfg, repo, st, it, gdef, cwd, gates, forced)
        if covered is not None:
            return covered
        started_on = G.tree_identity(cwd)
        marker, start_refusal = _start_marker_and_record(
            repo, item, gate, started_on, log, forced, gdef.timeout_s
        )
        if start_refusal is not None:
            return start_refusal
        started_at = clock.now_iso()
        done = _guarded(
            log,
            cfg,
            repo,
            agent,
            it,
            item,
            gate,
            gdef=gdef,
            gates=gates,
            cwd=cwd,
            scope=scope,
            forced=forced,
            rerun_failed=rerun_failed,
            started_on=started_on,
            started_at=started_at,
            marker=marker,
        )
    if isinstance(done, O.Outcome):
        return done
    result, ev, reason = done
    data: dict[str, Any] = {"gate": gate, "outcome": result, "evidence": ev, "id": item}
    if failing := FK.failure_text(ev):
        data["failure_text"] = failing  # for the terminal; the evidence carries the same facts
    exit_code = OUTCOME_EXIT[result]
    if exit_code == O.OK:
        return O.ok("gate.run", **data)
    if exit_code == O.FAIL:
        return O.failed("gate.run", reason or f"{gate} failed", **data)
    return O.nothing("gate.run", reason or f"{gate} could not report", **data)


def _record_unavailable_reliably(log, cfg, repo, it, gate, reason, evidence, gates, forced) -> bool:
    """Record ``unavailable`` for a run whose outcome the event-log lock would not let it
    write, retrying a bounded number of times so a transient lock holder does not lose a
    detached run. Returns whether the outcome landed on the record (B054959b3c4)."""
    for attempt in range(_RECORD_LOCK_RETRIES + 1):
        try:
            R.record_measured(
                log,
                cfg,
                repo,
                it,
                gate,
                "unavailable",
                reason=reason,
                evidence=evidence,
                gates=gates,
                forced=forced,
            )
            return True
        except TimeoutError:
            if attempt < _RECORD_LOCK_RETRIES:
                CLOCK.sleep(_RECORD_LOCK_RETRY_S)
    return False


def _say_progress(text: str) -> None:
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


@contextlib.contextmanager
def _run_identity(enabled: bool) -> Iterator[str]:
    """Bind a unique per-invocation run id in ``DDFLOW_CI_RUN_ID`` for ``ci`` gate runs so
    ``_progress_watch`` and ``suitelock`` distinguish this invocation from another run under
    the same agent identity (B-ci-gate-progress-run-identity).

    Ports and adapters: generates ids via ``ENTROPY`` (`ddflow.adapters.entropy`) and binds the
    process environment via ``ENV`` (`ddflow.adapters.env`), restoring only if unchanged."""
    if not enabled:
        yield ""
        return
    run_id = ENTROPY.token_hex(16)
    prev = ENV.get(SL.RUN_ID_ENV)
    ENV.set(SL.RUN_ID_ENV, run_id)
    try:
        yield run_id
    finally:
        if ENV.get(SL.RUN_ID_ENV) == run_id:
            if prev is None:
                ENV.unset(SL.RUN_ID_ENV)
            else:
                ENV.set(SL.RUN_ID_ENV, prev)


@contextlib.contextmanager
def _progress_watch(
    cfg,
    agent: str,
    say: Callable[[str], None] = _say_progress,
    *,
    text: Callable[[float], str] | None = None,
    run_id: str = "",
) -> Iterator[None]:
    """Say what a running ``ci`` gate is doing every ``[ci].progress_s`` seconds, until the
    block ends. The gate captures its command's output, so without this a foreground caller
    cannot tell a queued or testing run from a stalled one (B-ci-gate-silent-progress). A
    daemon thread only READS the suite lock's state and writes a line, so it touches none of
    the run's bookkeeping; 0 keeps it silent; it never outlives the block.

    Ports and adapters: the clock is the `CLOCK` port, the suite-lock read is
    `suitelock.progress_text` (services layer, read-only), the output is the injectable ``say``
    (default: stderr), the wait is a `threading.Event`; this api-layer function only composes."""
    try:
        every = float(cfg.ci.progress_s or 0)
    except AttributeError:  # a caller with no config object: no lines
        every = 0.0
    if every <= 0:
        yield
        return
    stop = threading.Event()
    speaking = threading.Lock()
    began = CLOCK.monotonic()
    active_run_id = run_id or ENV.get(SL.RUN_ID_ENV) or ""
    describe = text or (lambda elapsed: SL.progress_text(cfg, agent, elapsed, run_id=active_run_id))

    def loop() -> None:
        while not stop.wait(every):
            with contextlib.suppress(Exception):  # a progress line never breaks the run
                line = describe(CLOCK.monotonic() - began)
                with speaking:  # the check and the line are one step: none after the run
                    if not stop.is_set():
                        say(line)

    thread = threading.Thread(target=loop, daemon=True, name="ci-gate-progress")
    try:
        thread.start()
    except RuntimeError:  # no thread to be had: the run goes on without progress lines
        yield
        return
    try:
        yield
    finally:
        got = speaking.acquire(timeout=2)  # waits out a line being said, bounded
        stop.set()
        if got:
            speaking.release()
        thread.join(2)


def _effective_caller(log, it, agent: str) -> str:
    """The identity the nested `ci run` takes its suite slot under: the same rule `_execute`
    uses to name its caller (the argument, else the item's lease holder, else the log's agent)."""
    return agent or (it.lease.holder if it.lease is not None else log.agent_id) or ""


def _guarded(log, cfg, repo, agent, it, item, gate, **run):
    """`_execute` with the started-marker held and a SIGTERM/SIGHUP turned into a recorded
    `unavailable` (B58842554a7). ``run`` is `_execute`'s keywords."""
    started_on, started_at, gates, forced = (
        run["started_on"],
        run["started_at"],
        run["gates"],
        run["forced"],
    )
    marker = run.pop("marker")
    try:
        with (
            RUN.terminating(KF.enabled(cfg)),
            _run_identity(gate == "ci"),
            _progress_watch(cfg, _effective_caller(log, it, agent))
            if gate == "ci"
            else nullcontext(),
        ):
            return _execute(log, cfg, repo, agent, it, item, gate, **run)
    except RUN.RunTerminated as stop:
        reason = f"the run was terminated by {stop.signame} before its command finished"
        _log, _cfg, now = _load(repo, agent)
        rec = now.items[item].gates.get(gate) if item in now.items else None
        if _recorded_since(rec, started_at):
            # Something was recorded while the run lived: that stands, as in the sweep.
            return O.nothing("gate.run", reason, gate=gate, outcome="", evidence={}, id=item)
        R.record_measured(
            log,
            cfg,
            repo,
            it,
            gate,
            "unavailable",
            reason=reason,
            evidence=KF.terminated_evidence(started_on, stop.signame, stop.facts),
            gates=gates,
            forced=forced,
        )
        return O.nothing("gate.run", reason, gate=gate, outcome="unavailable", evidence={}, id=item)
    except TimeoutError as err:
        # The event-log lock could not be acquired to write the run's outcome, so the run
        # would otherwise die with a raw traceback and no record at all (B054959b3c4).
        reason = (
            "the run's outcome could not be recorded: the event-log lock was not acquired "
            f"in time ({err}). The gate stays unrecorded -- retry when the machine is less "
            "loaded (see `ddflow doctor`)."
        )
        _log, _cfg, now = _load(repo, agent)
        rec = now.items[item].gates.get(gate) if item in now.items else None
        if _recorded_since(rec, started_at):
            # Something was recorded while the run lived: that stands, as in the sweep.
            return O.nothing("gate.run", reason, gate=gate, outcome="", evidence={}, id=item)
        _record_unavailable_reliably(
            log,
            cfg,
            repo,
            it,
            gate,
            reason,
            evidence={"started_tree_sha": started_on, "lock_timeout": str(err)},
            gates=gates,
            forced=forced,
        )
        return O.nothing(
            "gate.run",
            reason,
            gate=gate,
            outcome="unavailable",
            evidence={"lock_timeout": str(err)},
            id=item,
        )
    finally:
        RUN.clear_started(marker)


def _scoped(log, cfg, repo, st, it, gdef, cwd, gates, forced):
    """(the unit_tests scope or None, the gate to run, the outcome when ci covered it or None)."""
    if gdef.id != "unit_tests":
        return None, gdef, None
    scope = TSC.unit_tests_scope(cfg, st, it, gdef.command, cwd)
    if scope.scope == "covered" and forced:  # forcing a gate asks for it to run
        scope = TSC.Scope("full", "forced: this gate ran although the ci gate covered it")
    if scope.scope == "deferred" and forced:
        scope = TSC.Scope("full", "forced: this gate ran although its suite was left to the run")
    if scope.needs_ci and not forced:  # never the whole suite unasked: refuse, say rerun ci
        refusal = O.refused(
            "gate.run", scope.why, id=it.id, gate=gdef.id, outcome="", evidence=scope.evidence()
        )
        return scope, gdef, refusal
    if scope.scope == "deferred":
        return scope, gdef, _left_to_the_run(log, cfg, repo, it, gdef.id, cwd, scope, gates, forced)
    if scope.scope == "covered":
        return scope, gdef, _covered_by_ci(log, cfg, repo, it, gdef.id, cwd, scope, gates, forced)
    return scope, replace(gdef, command=scope.command) if scope.command else gdef, None


def _left_to_the_run(log, cfg, repo, it, gate, cwd, scope, gates, forced) -> O.Outcome:
    """Record ``gate`` partial without a run: its whole suite is left to the scheduled run, the
    ci gate having left it there on this very tree (D-deferred-full-suite-2026-12-01)."""
    ev: dict[str, Any] = {**scope.evidence(), "tree_sha": G.tree_identity(cwd)}
    reason = f"awaits the scheduled whole-suite run: {scope.why}"
    R.record_measured(
        log, cfg, repo, it, gate, "partial", reason=reason, evidence=ev, gates=gates, forced=forced
    )
    return O.nothing("gate.run", reason, gate=gate, outcome="partial", evidence=ev, id=it.id)


def _covered_by_ci(log, cfg, repo, it, gate, cwd, scope, gates, forced) -> O.Outcome:
    """Record ``gate`` passed without a run: the item's ci gate took every test it would, on
    this tree (D-test-economy-r2). The evidence names the ci run and the scope."""
    ev: dict[str, Any] = {
        **scope.evidence(),
        "note": f"covered by {scope.covered_by}",
        "tree_sha": G.tree_identity(cwd),
    }
    R.record_measured(log, cfg, repo, it, gate, "passed", evidence=ev, gates=gates, forced=forced)
    return O.ok("gate.run", gate=gate, outcome="passed", evidence=ev, id=it.id)


def _ignored_approval_refusal(
    approval: str, approval_stamp: dict, gate: str, item: str, outcome: str, refused
):
    """What `record` refuses when `--approval` turns out not to be spent, else ``refused``.

    `--approval` (an id, or 'request') was dropped silently when nothing needed it (bug
    Be2de070703): for a non-skip outcome an agent may record directly, a passed
    `--approval` has nothing to approve, so refuse it and name the real route. The real
    refusal `_agent_skip_refusal` already returned is kept first: a skip over a failed
    review still needs the operator, so a passed-but-unspent `--approval` on THAT call is
    not "no approval needed" and the real refusal must not be clobbered. Broken out of
    ``record`` so its loop count stays under the complexity ratchet."""
    if refused is not None:
        return refused
    if approval and not approval_stamp:
        return O.refused(
            "gate.record",
            f"recording {gate} as {outcome} needs no operator's approval, so --approval "
            "was ignored -- nothing was filed or spent. Record it directly (no approval is "
            f"needed for it), or have the operator accept the recorded gate with "
            f"`ddflow approve {item} {gate}`.",
            id=item,
            gate=gate,
            outcome=outcome,
        )
    return None


def _deferred_ci(
    gate: str, result: str, reason: str, evidence: Evidence, skip: bool
) -> tuple[str, str]:
    """A ddflow `ci` run whose whole suite was left to the scheduled run: its pass awaits that
    run (partial), never passed. Anything else is returned as it came."""
    if gate != "ci" or skip or not evidence.ran_by:
        return result, reason
    settled, why = DO.settle_deferred(result, evidence.ci_scope)
    return settled, why or reason


def record(  # noqa: PLR0913 -- one keyword per facet of a gate record; all keyword-only
    repo: Path,
    item: str,
    gate: str,
    *,
    outcome: str = "",
    skip: bool = False,
    reason: str = "",
    evidence: Evidence | None = None,
    agent: str = "",
    called_from: Path | None = None,
    force: bool = False,
    approval: str = "",
) -> O.Outcome:
    """Record an outcome an agent produced, or skip the gate on the record.

    One function for both because they differ in exactly two places — the outcome is
    forced to `skipped`, and a skip records no magnitude, since nothing was reviewed and
    a diff size would imply an inspection that did not happen.
    """

    # `None`, not a shared default instance: a mutable default is one object for every
    # call, and `Evidence` is a dataclass somebody will add a list field to.
    evidence = evidence or Evidence()
    resolved = _resolve(repo, item, gate, agent)
    if isinstance(resolved, O.Outcome):
        return resolved
    log, cfg, st, it, gdef, gates = resolved

    refused, approval_stamp = _agent_skip_refusal(
        it,
        gdef,
        gate,
        item,
        agent,
        hard_skip := skip or outcome == "skipped",
        outcome != "failed",
        G.required_gates(cfg, gates),
        gated=_override_gate(log, cfg, it, gate, item, (skip, outcome), approval, reason),
    )
    refused = _ignored_approval_refusal(approval, approval_stamp, gate, item, outcome, refused)
    if refused is not None:
        return refused
    # B97106be46a: a refused skip already says which case it is (the refusal names the
    # request id); a skip that was NOT refused must say so too. See `_not_gated_skip_note`.

    # Recording over another clone's live lease replaces what its holder recorded (last
    # event wins): `--force` with the reason the record carries anyway (B90b43dd2d8).
    refusal, forced_by = guard_record(
        log, cfg, st, it, force=force, reason=reason, what=f"recording {gate}", gate=gate
    )
    if refusal:
        return O.refused("gate.record", refusal, id=item, gate=gate, outcome="")

    ordered = _order_gate(log, cfg, st, item, gate, recording=True, defs=gates, repo=repo)
    if isinstance(ordered, O.Outcome):
        return ordered
    # The `warn` note. Carried rather than printed, so the surface decides where it goes
    # -- and so it is not silently lost, which is exactly what happened when this moved
    # out of `cmd_gate`: the api computed `ahead` and threw it away, and
    # `test_recording_a_gate_out_of_order_says_so` caught it on the full suite.
    warning = R.Order(ordered).note(gate, cfg.gates.enforce_order)
    warning = _not_gated_skip_note(
        warning,
        approval_stamp,
        it,
        gdef,
        gate,
        hard_skip,
    )

    result = "skipped" if skip else outcome
    result, reason = _deferred_ci(gate, result, reason, evidence, skip)
    ev, bad = _evidence_fields(evidence, item, gate, approval_stamp, cfg)
    if bad is not None:
        return bad

    warning = _docs_gate_export(
        repo,
        cfg,
        ev,
        warning,
        applies=not skip and (gate, it.kind, result) == ("docs", "phase", "passed"),
    )

    wt: Path | None = None
    if not skip:
        # WHICH tree and HOW MUCH, for AGENT gates too. These were added to
        # `run_command_gate` only, so they never reached the gates the rationale was
        # written about: "a review gate that passed over 4,000 changed lines in two
        # minutes is a different claim from one that passed over 12" -- and `rubber_duck`,
        # `critic` and `standards` are all agent gates recorded through this branch. The
        # feature missed its own motivating case.
        # Where the item's work is (B8be9373cf5): from its worktree, not the primary.
        wt, held = item_tree(repo, cfg, st, it, called_from)
        if held:
            # Recorded all the same: an agent gate is the agent's assertion, and an
            # orchestrator records gates for many items from wherever it stands. Only the
            # MEASUREMENT is ddflow's, and it is not taken from another item's tree.
            warning = " ".join(
                filter(
                    None,
                    [
                        warning,
                        f"NOTE: you are in {held}'s worktree, so nothing was measured for {item}.",
                    ],
                )
            )
        # MEASURED, and passed apart from what the caller supplied: merged into `ev`
        # they made every bare pass look evidenced (bug Bbc9a7ee3f2). Nothing, rather
        # than another item's tree, when the caller stands in one.

    # A command gate's pass is `gate run`'s to give (Bed643a611b); and what a hand record
    # could not measure is said in it (Bb305b43f56).
    why, extra = HR.hand_record(
        it, gdef, gate, result, agent_marker(agent), wt, evidence, log.agent_id, skip=skip
    )
    if why:
        return O.refused("gate.record", why, id=item, gate=gate, outcome=result)
    ev.update(extra)

    vetted = _vet_claims(repo, cfg, st, log, it, gdef, gate, wt, evidence, skip)
    if vetted.refusal:
        return O.refused("gate.record", vetted.refusal, id=item, gate=gate, outcome=result)
    if not force and (
        why := _implement_without_commits(
            repo, cfg, it, gate, result, wt, _has_research_note(st, it)
        )
    ):
        return O.refused("gate.record", why, id=item, gate=gate, outcome=result)
    ev.update(vetted.evidence)
    warning = " ".join(filter(None, [warning, vetted.note]))
    by, note = _roborev_reviewer(repo, wt, gate, ev, evidence.model, skip=skip, gdef=gdef)
    warning = " ".join(filter(None, [warning, note]))

    warning = " ".join(filter(None, [warning, G.untriaged_note(it, gate)]))
    try:
        R.record_measured(
            log,
            cfg,
            repo,
            it,
            gate,
            result,
            reason=reason,
            evidence=ev or None,
            gates=gates,
            by=by,
            tree=wt,
            owner_of=G.record_owner(st),
            forced=bool(forced_by),
        )
    except ValueError as exc:
        if gdef is not None and gdef.is_human_gate:
            return O.refused("gate.record", str(exc), id=item, gate=gate, outcome=result)
        return O.failed("gate.record", str(exc), id=item, gate=gate, outcome=result)
    # A SKIP files nothing about the item being settled -- the follow-up task is the log
    # entry and the reminder, and only `skip_followup = 'auto'` adds it (a skip today
    # records nothing extra). A NON-skip settles the follow-up: the gate has been
    # answered, so its re-run is no longer owed.
    warning = " ".join(
        filter(
            None, [warning, SF.record_side_effect(log, st, cfg, item, gate, result == "skipped")]
        )
    )
    return O.ok("gate.record", id=item, gate=gate, outcome=result, ahead=ordered, warning=warning)
