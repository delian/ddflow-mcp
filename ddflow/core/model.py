"""Domain model and the fold — the deterministic projection of the event log.

``fold(events) -> State`` is a pure function. Same events in, same state out, on any
machine, in any process, at any time. Every rule in this module is therefore testable
without touching a disk, and ``ddflow rebuild`` is just ``fold`` over everything.

The hierarchy is deliberately two levels plus a grouping:

    Plan  ->  Phase  ->  Task

A **Phase** is a unit of *review* — it has its own research, its own whole-phase test
pass, its own live smoke run, and it merges as a coherent feature. A **Task** is a unit
of *execution* — one agent, one worktree, one pipeline, one merge. Both carry
``needs`` (dependencies), so a task may depend on a task in another phase and a phase
may depend on another phase. Anything deeper than this (epics, sub-sub-tasks) is
representable by making a phase's task depend on another's, and the extra level costs
more in bookkeeping than it buys.
"""

from __future__ import annotations

from collections.abc import Callable

from .events import (
    CAPABILITIES_KIND,
    OLDER_MARK,
    REPAIR_APPLIED_KIND,
    SCHEMA_VERSION,
    SEEN_KIND,
    SKEW_OVERRIDDEN_KIND,
    UPGRADE_APPLIED_KIND,
    Event,
    changelog_of,  # noqa: F401  -- re-exported: model.py imported it before the split
    version_key,  # noqa: F401  -- re-exported: model.py imported it before the split
)
from .handlers._common import (  # noqa: F401
    _item,
)
from .handlers.agentsmoke import AGENTSMOKE_HANDLERS
from .handlers.approvals import APPROVAL_HANDLERS
from .handlers.batch import BATCH_HANDLERS
from .handlers.defs import DEF_HANDLERS
from .handlers.exports import (
    _h_export_acknowledged,
    _h_export_disabled,
    _h_export_enabled,
)
from .handlers.flow import (  # noqa: F401
    _PR_FIELDS,
    _h_back_merge_recorded,
    _h_deploy_recorded,
    _h_flow_chosen,
    _h_merge_reconciled,
    _h_port_applied,
    _h_pr_changes_requested,
    _h_pr_closed,
    _h_pr_merged,
    _h_pr_opened,
    _h_pr_synced,
    _h_release_closed,
    _h_release_opened,
    _h_release_tagged,
    _h_worktree_adopted,
    _h_worktree_created,
    _h_worktree_merged,
    _h_worktree_removed,
    _pr,
)
from .handlers.gates import (  # noqa: F401
    _count_recording,
    _h_cadence,
    _h_gate,
    _h_gate_out_of_order,
    _h_review_triaged,
    _h_reviewer_approved,
    _h_reviewer_configured,
)
from .handlers.installmanifest import INSTALLMANIFEST_HANDLERS
from .handlers.items import (  # noqa: F401
    _apply_definition,
    _definition,
    _h_added,
    _h_item_reworked,
    _h_need_lifted,
    _h_removed,
    _h_reopened,
    _h_state,
    _h_unblocked,
    _h_updated,
    _safe_parent,
)
from .handlers.jobs import (  # noqa: F401
    SCHEDULE_FIELDS,
    TRIGGER_FIRES_KEPT,
    TRIGGER_RUNS_KEPT,
    TRIGGER_SUPPRESSIONS_KEPT,
    _h_external,
    _h_job_ended,
    _h_job_started,
    _h_schedule_defined,
    _h_schedule_removed,
    _h_schedule_updated,
    _h_trigger_evaluated,
    _h_trigger_fired,
    _h_trigger_suppressed,
    _schedule_with,
)
from .handlers.knowledge import (
    _h_bug_fixed,
    _h_bug_found,
    _h_bug_invalid,
    _h_bug_reopened,
    _h_bug_reported_upstream,
    _h_bug_tagged,
    _h_decision,
    _h_decision_superseded,
    _h_lesson,
    _h_memory,
    _h_memory_forgotten,
    _h_memory_redacted,
    _h_research,
)
from .handlers.lanerelease import LANERELEASE_HANDLERS
from .handlers.leases import (  # noqa: F401
    _displace,
    _h_lease_acquired,
    _h_lease_gone,
    _h_lease_renewed,
    _h_resolved,
    _hold,
    _join,
    _key,
    _known,
    _late_renewal,
    _redisplay,
    _released_claim,
    _widen,
    _withdraw_claim,
)
from .handlers.links import (  # noqa: F401
    _h_link_recorded,
    _h_record_extended,
    _link,
    _linking,
    _links,
    link_targets,
)
from .handlers.probe import PROBE_HANDLERS
from .handlers.record_update import UPDATE_HANDLERS
from .handlers.sessions import (  # noqa: F401
    CI_RESULTS_KEPT,
    _h_ci_result,
    _h_ddflow_capabilities,
    _h_ddflow_seen,
    _h_repair_applied,
    _h_session_ended,
    _h_session_note,
    _h_session_prompt,
    _h_session_started,
    _h_skew_overridden,
    _h_upgrade_applied,
    _session,
)
from .handlers.suggestions import SUGGESTION_HANDLERS
from .handlers.tokens import TOKEN_HANDLERS
from .handlers.waiting import WAITING_HANDLERS

# The records live in `records.py` and the handlers in `handlers/`; every name is re-exported
# here, so `from ddflow.core.model import State, Item, fold, HANDLERS, ...` keeps working.
from .records import (  # noqa: F401
    ABANDONED,
    ADD_RELATIONS,
    BLOCKED,
    DEFAULT_LEASE_TTL_S,
    DONE,
    GATE_OUTCOMES,
    LINK_RELATIONS,
    OPEN,
    OUTCOME_MARK,
    REVIEW,
    RUNNING,
    WORK_KINDS,
    Bug,
    Decision,
    FoldProblem,
    GateOutcome,
    GateRecord,
    GateRun,
    Item,
    Job,
    Lease,
    Lesson,
    Memory,
    PullRequest,
    RecordLinks,
    Release,
    ResearchNote,
    Schedule,
    Session,
    State,
    _claim,
    _clashing,
    _overlaps,
    _span,
    work_kind,
)
from .upcasters import NewerPayload, upcast

# ---------------------------------------------------------------------------------
# Event handlers.
#
# One function per event kind, and ``HANDLERS`` is the ONLY declaration of the
# vocabulary -- ``events.KINDS`` is derived from it. The alternative, a long if/elif
# ladder beside a separately-maintained set of kind strings, makes the vocabulary and
# its interpretation two lists that nothing forces to agree: a kind can be declared and
# never handled (folds to "nothing happened") or handled and never declared (rejected
# at append time). Deriving one from the other removes the disagreement structurally.
# ---------------------------------------------------------------------------------


def _h_merge_forced(st: State, ev: Event) -> None:
    """`merge.forced`: the record of a merge landed over unsettled required gates. It changes no
    state: `worktree.merged` is what moved the item; this names the gates and the approval."""


def _h_branch_synced(st: State, ev: Event) -> None:
    """`branch.synced`: the record of `ddflow sync` merging an item's base into its branch. It
    changes no state: the merge moved git refs; this names the base sha, the commits merged, the
    relevant count and the gate outcomes still valid or stale, so the drift notice and the report
    can read them."""


def _h_path_moved(st: State, ev: Event) -> None:
    """`path.moved`: a rename, move or package split a merge landed, one event per move, plus
    an ``how = "unavailable"`` record when git could not detect (never read as a move). The
    move list is derived from these alone (MV-path-moves), so replay rebuilds it. A git
    failure stays OUT of `State.moves` and only its merge sha is kept as `moves_unavailable`."""
    if not {"old", "new", "sha", "how"}.issubset(ev.data):
        return
    if ev.data["how"] == "unavailable":
        st.moves_unavailable.append(ev.data["sha"])
    else:
        st.moves.append(ev.data)


HANDLERS: dict[str, Callable[[State, Event], None]] = {
    "phase.added": _linking(lambda st, ev: _h_added(st, ev, "phase")),
    "task.added": _linking(lambda st, ev: _h_added(st, ev, work_kind(ev.data))),
    "phase.updated": lambda st, ev: _h_updated(st, ev, "phase"),
    "task.updated": lambda st, ev: _h_updated(st, ev, "task"),
    "phase.removed": lambda st, ev: _h_removed(st, ev, "phase"),
    "task.removed": lambda st, ev: _h_removed(st, ev, "task"),
    "lease.acquired": _h_lease_acquired,
    "lease.renewed": _h_lease_renewed,
    "lease.released": _h_lease_gone,
    "lease.expired": _h_lease_gone,
    "item.started": _h_state(RUNNING),
    "item.blocked": _h_state(BLOCKED),
    "item.unblocked": _h_unblocked,
    "item.resolved": _h_resolved,
    "item.completed": _h_state(DONE),
    "phase.completed": _h_state(DONE),
    "phase.need_lifted": _h_need_lifted,
    "item.reopened": _h_reopened,
    "item.reworked": _h_item_reworked,
    "item.abandoned": _h_state(ABANDONED),
    **{f"gate.{o}": _h_gate(o) for o in ("started", *GATE_OUTCOMES)},
    "review.triaged": _h_review_triaged,
    "worktree.created": _h_worktree_created,
    # NOT the same handler. The two kinds were folded identically on the reasoning that
    # "the item is bound to a path and a branch either way" -- which threw away the one
    # bit that matters: whether ddflow made the tree. `remove_on_merge` then deleted the
    # agent's own worktree, the failure the adoption commit called worse than the one it
    # was fixing and claimed to prevent. A distinction kept only in the LOG is a
    # distinction the projection cannot act on.
    "worktree.adopted": _h_worktree_adopted,
    "worktree.merged": _h_worktree_merged,
    "merge.forced": _h_merge_forced,
    "merge.reconciled": _h_merge_reconciled,
    "branch.synced": _h_branch_synced,
    "path.moved": _h_path_moved,
    "worktree.removed": _h_worktree_removed,
    "pr.opened": _h_pr_opened,
    "pr.synced": _h_pr_synced,
    "pr.changes_requested": _h_pr_changes_requested,
    "pr.merged": _h_pr_merged,
    "pr.closed": _h_pr_closed,
    "port.applied": _h_port_applied,
    "flow.chosen": _h_flow_chosen,
    "backmerge.recorded": _h_back_merge_recorded,
    "deploy.recorded": _h_deploy_recorded,
    "release.opened": _h_release_opened,
    "release.tagged": _h_release_tagged,
    "release.closed": _h_release_closed,
    "bug.found": _linking(_h_bug_found),
    "bug.fixed": _h_bug_fixed,
    "bug.invalid": _h_bug_invalid,
    "bug.reopened": _h_bug_reopened,  # first writer: api/bug_reopen.py
    "bug.tagged": _h_bug_tagged,
    "bug.reported_upstream": _h_bug_reported_upstream,
    "lesson.recorded": _linking(_h_lesson),
    "research.recorded": _linking(_h_research),
    "decision.recorded": _linking(_h_decision),
    "decision.superseded": _h_decision_superseded,
    "memory.recorded": _linking(_h_memory),
    "job.started": _h_job_started,
    "external.observed": _h_external,
    "job.ended": _h_job_ended,
    "memory.forgotten": _h_memory_forgotten,
    "memory.redacted": _h_memory_redacted,
    "session.started": _h_session_started,
    "session.prompt": _h_session_prompt,
    "ci.result": _h_ci_result,
    "session.note": _h_session_note,
    "session.ended": _h_session_ended,
    "gate.out_of_order": _h_gate_out_of_order,
    "cadence.ran": _h_cadence,
    # first writer: api/schedule.py (define / update / remove)
    "schedule.defined": _h_schedule_defined,
    "schedule.updated": _h_schedule_updated,
    "schedule.removed": _h_schedule_removed,
    # first writer: api/schedule.py trigger_evaluate
    "trigger.evaluated": _h_trigger_evaluated,
    "trigger.fired": _h_trigger_fired,
    "trigger.suppressed": _h_trigger_suppressed,
    "reviewer.configured": _h_reviewer_configured,
    "reviewer.approved": _h_reviewer_approved,
    # first writer: services/approval.py grant / use
    **APPROVAL_HANDLERS,
    # first writer: services/waiting.py register (a refused claim or `update --globs`)
    **WAITING_HANDLERS,
    # first writer: services/handoff/events.py (propose, then the moves)
    **SUGGESTION_HANDLERS,
    # first writer: api/mergequeue_add.py (`queue add --release`)
    **LANERELEASE_HANDLERS,
    # first writer: services/batchgate.py (the batch record of batched gates)
    **BATCH_HANDLERS,
    # first writer: services/installmanifest.py (an onboarding writer's run)
    **INSTALLMANIFEST_HANDLERS,
    # first writer: services/agent_smoke.py (a live smoke run)
    **AGENTSMOKE_HANDLERS,
    # first writer: api/probe.py (`ddflow probe`)
    **PROBE_HANDLERS,
    # first writer: services/auth.py (a redeemed pairing, a revocation)
    **TOKEN_HANDLERS,
    # first writer: api/record_update.py (`ddflow update <bug|lesson|research|...>`)
    **UPDATE_HANDLERS,
    "record.extended": _h_record_extended,
    "link.recorded": _h_link_recorded,
    "export.enabled": _h_export_enabled,
    "export.disabled": _h_export_disabled,
    "export.acknowledged": _h_export_acknowledged,
    # first writer: api/defs.py (record / update / retire / supersede / merge)
    **DEF_HANDLERS,
    SEEN_KIND: _h_ddflow_seen,
    # first writer: infra/log.py (the write that first uses a capability)
    CAPABILITIES_KIND: _h_ddflow_capabilities,
    SKEW_OVERRIDDEN_KIND: _h_skew_overridden,
    UPGRADE_APPLIED_KIND: _h_upgrade_applied,
    # first writer: services/repairs apply
    REPAIR_APPLIED_KIND: _h_repair_applied,
}


def known_kinds() -> frozenset[str]:
    """The event vocabulary, DERIVED from `HANDLERS`.

    Declaring it separately would make the vocabulary and its interpretation two lists that
    nothing forces to agree — a kind could be declared and never handled (folding silently
    to "nothing happened"), or handled and never declared (rejected at append time).

    Lives HERE, next to the handlers it derives from, rather than in `events`. It was in
    `events` with a lazy `from .model import HANDLERS`, which made the two a mutually
    importing pair held apart by one deferred import; `model` imports `Event` eagerly
    because it is in every signature, so one eager edge already existed and a second would
    have been an ImportError at startup. Its only consumer is `infra/log.py`'s append-time
    check, and `infra` may import `core` — so the derivation moves to the owner of the
    data and the cycle is gone rather than balanced (B127).
    """
    return frozenset(HANDLERS)


_SESSION_TEXT = ("session.prompt", "session.note")


def _problem(st: State, ev: Event, exc: Exception) -> None:
    st.fold_problems.append(
        FoldProblem(
            event=ev.id,
            kind=ev.kind,
            lamport=ev.lamport,
            agent=ev.agent,
            error=f"{type(exc).__name__}: {exc}",
        )
    )


def _notify(observe: Callable[[State, Event], None] | None, st: State, ev: Event | None) -> None:
    """Hand `fold`'s observer the state after `ev` (nothing before the first event)."""
    if observe is not None and ev is not None:
        observe(st, ev)


def fold(
    events: list[Event],
    *,
    strict: bool = True,
    observe: Callable[[State, Event], None] | None = None,
) -> State:
    """Replay events into state. Pure; no I/O; deterministic.

    Each event is first brought to the current shape of its kind (`upcasters.upcast`).

    ``strict`` raises on an unknown kind, a payload newer than this code, and an event its
    handler cannot apply. Non-strict is for reading a log written by a NEWER ddflow than
    this one, where forward compatibility beats correctness of the unknown part -- but it
    counts what it skipped (`skipped_kinds`) and records what it could not apply
    (`fold_problems`), which doctor names.

    ``observe(state, event)`` is called once the event has been applied (or skipped), for
    every event in order: a read-only look at each intermediate state, which the replay
    round trip uses to see a record disappear at the event that removed it.
    """
    st = State()
    # An adopted orphan lives on as the copy under its session; the id-less original
    # stays in the append-only log but is not folded, or its text would appear twice.
    adopted = {
        ev.data["adopted_from"]
        for ev in events
        if ev.kind in _SESSION_TEXT and isinstance(ev.data, dict) and ev.data.get("adopted_from")
    }
    prev: Event | None = None
    for ev in events:
        _notify(observe, st, prev)
        prev = ev
        st.event_count += 1
        st.last_lamport = max(st.last_lamport, ev.lamport)
        if ev.kind in _SESSION_TEXT and ev.id in adopted:
            continue
        if ev.schema > SCHEMA_VERSION:
            # Written by a ddflow whose event shape this code does not know: refused when
            # strict, like an unknown kind, else counted like a skipped kind so the same
            # "run the newer ddflow" advice applies. Never guessed at.
            if strict:
                raise ValueError(
                    f"event {ev.kind!r} at lamport {ev.lamport} has schema {ev.schema}; "
                    f"this code knows {SCHEMA_VERSION}"
                )
            key = f"{ev.kind} (schema {ev.schema})"
            st.skipped_kinds[key] = st.skipped_kinds.get(key, 0) + 1
            continue
        try:
            cur = upcast(ev)  # the current shape of its kind; the same object at version 1
        except NewerPayload:
            # A payload shape from a NEWER ddflow: preserved in the log, counted, never
            # guessed at -- the same handling and advice as an unknown kind (D-compat 2).
            if strict:
                raise
            key = f"{ev.kind} (payload v{ev.data.get('v')})"
            st.skipped_kinds[key] = st.skipped_kinds.get(key, 0) + 1
            continue
        except Exception as exc:
            if strict:
                raise
            _problem(st, ev, exc)
            continue
        # Provenance the LOG added to the payload, not part of the kind's shape: read from
        # the event as written, so an upcaster that rebuilds the payload cannot drop it.
        older = ev.data.get(OLDER_MARK)
        if older:
            st.older_version_events[str(older)] = st.older_version_events.get(str(older), 0) + 1
        handler = HANDLERS.get(cur.kind)
        if handler is None:
            if strict:
                raise ValueError(f"unknown event kind {cur.kind!r} at lamport {cur.lamport}")
            st.skipped_kinds[cur.kind] = st.skipped_kinds.get(cur.kind, 0) + 1
            continue
        if strict:
            handler(st, cur)
            continue
        try:
            handler(st, cur)
        except Exception as exc:
            # One malformed event no longer aborts the fold and hides every event after it
            # (B-uni-compat-events): it is recorded, `doctor` names it, and the fold goes on.
            _problem(st, cur, exc)
    _notify(observe, st, prev)
    return st
