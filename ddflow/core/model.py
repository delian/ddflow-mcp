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

# the handler and event names imported below are re-exported on purpose: `from ddflow.core.model import ...` keeps working (tests/test_model_layout.py)
# ruff: noqa: F401

from __future__ import annotations

import functools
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
    changelog_of,
    version_key,
)
from .firstrun import earliest_ts
from .gcpause import paused
from .handlers._common import (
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
from .handlers.flow import (
    _PR_FIELDS,
    _h_back_merge_recorded,
    _h_branch_synced,
    _h_deploy_recorded,
    _h_flow_chosen,
    _h_merge_forced,
    _h_merge_reconciled,
    _h_path_moved,
    _h_pins_regenerated,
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
from .handlers.gates import (
    _count_recording,
    _h_cadence,
    _h_gate,
    _h_gate_out_of_order,
    _h_review_triaged,
    _h_reviewer_approved,
    _h_reviewer_configured,
)
from .handlers.installmanifest import INSTALLMANIFEST_HANDLERS
from .handlers.items import (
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
from .handlers.jobs import (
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
    _h_bug_run_passed,
    _h_bug_stopped_failing,
    _h_bug_tagged,
    _h_decision,
    _h_decision_superseded,
    _h_lesson,
    _h_memory,
    _h_memory_forgotten,
    _h_memory_redacted,
    _h_research,
)
from .handlers.lane import LANE_HANDLERS
from .handlers.lanerelease import LANERELEASE_HANDLERS
from .handlers.leases import (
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
from .handlers.links import (
    _h_link_recorded,
    _h_record_extended,
    _link,
    _linking,
    _links,
    link_targets,
)
from .handlers.pausing import PAUSE_HANDLERS
from .handlers.probe import PROBE_HANDLERS
from .handlers.record_update import UPDATE_HANDLERS
from .handlers.recovery import _h_recovery_resumed
from .handlers.sessions import (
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
from .handlers.wake import WAKE_HANDLERS
from .model_handlers import HANDLERS

# The records live in `records.py` and the handlers in `handlers/`; every name is re-exported
# here, so `from ddflow.core.model import State, Item, fold, HANDLERS, ...` keeps working.
from .records import (
    ABANDONED,
    ADD_RELATIONS,
    BLOCKED,
    DEFAULT_LEASE_TTL_S,
    DONE,
    GATE_OUTCOMES,
    IMPORTED_MODEL,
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
    names_no_author,
    work_kind,
)
from .upcasters import NewerPayload, upcast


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


def _gc_paused(fn):
    @functools.wraps(fn)
    def inner(*args, **kwargs):
        with paused():
            return fn(*args, **kwargs)

    return inner


def _notify(observe: Callable[[State, Event], None] | None, st: State, ev: Event | None) -> None:
    """Hand `fold`'s observer the state after `ev` (nothing before the first event)."""
    if observe is not None and ev is not None:
        observe(st, ev)


def _foreign_family(kind: str) -> bool:
    """No handler at all for the record type ``kind`` names (the text before its first dot).

    A newer or unmerged ddflow's new family is a record this code neither holds nor decides
    from, so a strict fold counts it rather than refusing the whole log (B6ce33bb0b4: one
    branch's hook wrote `commit.authored` and every trigger and schedule stopped). A new
    VERB of a family handled here can change such a record, so it is not foreign.
    """
    if kind in HANDLERS:
        return False
    family = kind.partition(".")[0]
    return not any(k.partition(".")[0] == family for k in HANDLERS)


def strict_refuses(st: State) -> bool:
    """Would a strict fold of the events behind ``st``, a non-strict State, have raised?

    It recorded what it could not apply (`fold_problems`) and counted what it skipped
    (`skipped_kinds`); a strict fold refuses every one of those except a foreign family.
    A skip is keyed by its kind, then " (schema N)" or " (payload vN)" when that is why.
    """
    return bool(st.fold_problems) or any(
        " (schema " in key or not _foreign_family(key.partition(" (")[0])
        for key in st.skipped_kinds
    )


def _apply(st: State, ev: Event, adopted: set, strict: bool) -> None:
    """Apply ONE event to ``st`` (the body of `fold`'s loop, shared with `extend`)."""
    st.event_count += 1
    st.last_lamport = max(st.last_lamport, ev.lamport)
    if ev.kind in _SESSION_TEXT and ev.id in adopted:
        return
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
        return
    try:
        cur = upcast(ev)  # the current shape of its kind; the same object at version 1
    except NewerPayload:
        # A payload shape from a NEWER ddflow: preserved in the log, counted, never
        # guessed at -- the same handling and advice as an unknown kind (D-compat 2).
        if strict and not _foreign_family(ev.kind):
            raise
        key = f"{ev.kind} (payload v{ev.data.get('v')})"
        st.skipped_kinds[key] = st.skipped_kinds.get(key, 0) + 1
        return
    except Exception as exc:
        if strict:
            raise
        _problem(st, ev, exc)
        return
    # Provenance the LOG added to the payload, not part of the kind's shape: read from
    # the event as written, so an upcaster that rebuilds the payload cannot drop it.
    older = ev.data.get(OLDER_MARK)
    if older:
        st.older_version_events[str(older)] = st.older_version_events.get(str(older), 0) + 1
    handler = HANDLERS.get(cur.kind)
    if handler is None:
        if strict and not _foreign_family(cur.kind):
            raise ValueError(f"unknown event kind {cur.kind!r} at lamport {cur.lamport}")
        st.skipped_kinds[cur.kind] = st.skipped_kinds.get(cur.kind, 0) + 1
        return
    if strict:
        handler(st, cur)
        return
    try:
        handler(st, cur)
    except Exception as exc:
        # One malformed event no longer aborts the fold and hides every event after it
        # (B-uni-compat-events): it is recorded, `doctor` names it, and the fold goes on.
        _problem(st, cur, exc)


@_gc_paused
def fold(
    events: list[Event],
    *,
    strict: bool = True,
    observe: Callable[[State, Event], None] | None = None,
) -> State:
    """Replay events into state. Pure; no I/O; deterministic. The cyclic collector is paused
    while it runs (`gcpause`): a fold builds millions of long-lived objects and drops none.

    Each event is first brought to the current shape of its kind (`upcasters.upcast`).

    ``strict`` raises on an unknown kind, a payload newer than this code, and an event its
    handler cannot apply -- except an unknown kind of a family no handler here covers
    (`_foreign_family`), which is counted as non-strict counts it. Non-strict is for reading a log written by a NEWER ddflow than
    this one, where forward compatibility beats correctness of the unknown part -- but it
    counts what it skipped (`skipped_kinds`) and records what it could not apply
    (`fold_problems`), which doctor names.

    ``observe(state, event)`` is called once the event has been applied (or skipped), for
    every event in order: a read-only look at each intermediate state, which the replay
    round trip uses to see a record disappear at the event that removed it.
    """
    st = State()
    st.first_event_at = earliest_ts(events)
    adopted = adopted_ids(events)
    prev: Event | None = None
    for ev in events:
        _notify(observe, st, prev)
        prev = ev
        _apply(st, ev, adopted, strict)
    _notify(observe, st, prev)
    return st


def adopted_ids(events: list[Event]) -> set[str]:
    """The originals a session-text event in ``events`` adopted: an adopted orphan lives on as
    the copy under its session; the original stays in the append-only log but is not folded,
    or its text would appear twice."""
    return {
        ev.data["adopted_from"]
        for ev in events
        if ev.kind in _SESSION_TEXT and isinstance(ev.data, dict) and ev.data.get("adopted_from")
    }


def extend(
    st: State, events: list[Event], *, strict: bool = False, adopted: set[str] | None = None
) -> State:
    """Apply ``events`` that come AFTER everything ``st`` holds, in place: the incremental fold.

    The result is what `fold` of the old events plus these would give (`fold` is this applied
    to an empty state). A caller that holds a State and appends its own events uses it instead
    of folding the whole log again (bug B2cd3eb0396); the log stays the only record, the State
    a derived value that a fresh `fold` rebuilds.

    Refuses (ValueError, nothing applied) an event whose lamport is not after the state's own, and
    any session-text event: `fold` skips an adopted original wherever it sits in the log, which a
    State that already holds events cannot know, so such a log is folded whole instead. A caller
    that holds those events passes ``adopted`` (`adopted_ids` of them): then only a NEW
    adoption is refused, since its original may already be applied.
    """
    for ev in events:
        if ev.kind in _SESSION_TEXT and (
            adopted is None or (isinstance(ev.data, dict) and ev.data.get("adopted_from"))
        ):
            raise ValueError(
                f"event {ev.id} is session text, whose adoption `fold` decides: fold the log"
            )
    floor = st.last_lamport
    for ev in events:
        if ev.lamport <= floor:
            # older than what ``st`` holds: a fold would have placed it earlier (or skipped it as
            # an adopted original); a State cannot reorder, so the caller folds the log instead
            raise ValueError(f"event {ev.id} is not after the state's last event: fold the log")
        floor = ev.lamport
    for ev in events:
        if ev.ts and (not st.first_event_at or ev.ts < st.first_event_at):
            st.first_event_at = ev.ts  # as `fold`: the minimum, whatever the order
        _apply(st, ev, adopted or set(), strict)
    return st
