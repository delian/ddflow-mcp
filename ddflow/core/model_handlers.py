"""``HANDLERS`` — the event-handler registrations, extracted from ``model.py``.

The record dataclasses and ``State`` live in ``core/records.py`` and the event handlers
in ``core/handlers/<domain>.py``. ``HANDLERS`` is the ONLY declaration of the event
vocabulary -- ``events.KINDS`` is derived from it by ``model.known_kinds``. It moved here
so ``model.py`` stays small (B-split-model-handlers); ``model.py`` imports it back and
re-exports every ``_h_*`` name, so callers are unchanged.
"""

from __future__ import annotations

from collections.abc import Callable

from .events import (
    CAPABILITIES_KIND,
    REPAIR_APPLIED_KIND,
    SEEN_KIND,
    SKEW_OVERRIDDEN_KIND,
    UPGRADE_APPLIED_KIND,
    Event,
)
from .handlers.agentsmoke import AGENTSMOKE_HANDLERS
from .handlers.approvals import APPROVAL_HANDLERS
from .handlers.away import AWAY_HANDLERS
from .handlers.batch import BATCH_HANDLERS
from .handlers.controller import CONTROLLER_HANDLERS
from .handlers.defs import DEF_HANDLERS
from .handlers.exports import (
    _h_export_acknowledged,
    _h_export_disabled,
    _h_export_enabled,
)
from .handlers.flow import (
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
)
from .handlers.gates import (
    _h_cadence,
    _h_gate,
    _h_gate_out_of_order,
    _h_review_triaged,
    _h_reviewer_approved,
    _h_reviewer_configured,
)
from .handlers.installmanifest import INSTALLMANIFEST_HANDLERS
from .handlers.items import (
    _h_added,
    _h_item_reworked,
    _h_need_lifted,
    _h_removed,
    _h_reopened,
    _h_state,
    _h_unblocked,
    _h_updated,
)
from .handlers.jobs import (
    _h_external,
    _h_job_ended,
    _h_job_started,
    _h_schedule_defined,
    _h_schedule_removed,
    _h_schedule_updated,
    _h_trigger_evaluated,
    _h_trigger_fired,
    _h_trigger_suppressed,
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
    _h_lease_acquired,
    _h_lease_gone,
    _h_lease_renewed,
    _h_resolved,
)
from .handlers.links import (
    _h_link_recorded,
    _h_record_extended,
    _linking,
)
from .handlers.parking import PARKING_HANDLERS
from .handlers.pausing import PAUSE_HANDLERS
from .handlers.probe import PROBE_HANDLERS
from .handlers.procs import PROCS_HANDLERS
from .handlers.queue import QUEUE_HANDLERS
from .handlers.record_update import UPDATE_HANDLERS
from .handlers.recovery import RECOVERY_HANDLERS
from .handlers.schedule_fires import SCHEDULE_FIRE_HANDLERS
from .handlers.sessions import (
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
)
from .handlers.suggestions import SUGGESTION_HANDLERS
from .handlers.tokens import TOKEN_HANDLERS
from .handlers.waiting import WAITING_HANDLERS
from .handlers.wake import WAKE_HANDLERS
from .handlers.watch_events import WATCH_HANDLERS
from .records import (
    ABANDONED,
    BLOCKED,
    DONE,
    GATE_OUTCOMES,
    RUNNING,
    State,
    work_kind,
)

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


def _h_dispatch_audit(st: State, ev: Event) -> None:
    """Dispatch flags/audits are derived from the ordered events; no duplicate fold state."""
    return None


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
    "pins.regenerated": _h_pins_regenerated,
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
    "bug.run_passed": _h_bug_run_passed,  # first writer: api/knowledge/bug_passes.py
    "bug.stopped_failing": _h_bug_stopped_failing,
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
    # AD-tick-contract: ordered audit/flag events; projections derive them on demand.
    "dispatch.paused": _h_dispatch_audit,
    "dispatch.acted": _h_dispatch_audit,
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
    **LANE_HANDLERS,
    **CONTROLLER_HANDLERS,
    **LANERELEASE_HANDLERS,
    **PAUSE_HANDLERS,
    # first writer: services/schedule_tick.py (the lazy tick claims, then runs, a due job)
    **SCHEDULE_FIRE_HANDLERS,
    # first writer: services/watch (the schedule tick's `watch` stage)
    **WATCH_HANDLERS,
    # first writer: services/parking.py (a lease that ends with work attached, `lanes park`)
    **PARKING_HANDLERS,
    # first writer: services.recovery (one actual bounded expiry/resume per lease effect)
    **RECOVERY_HANDLERS,
    **WAKE_HANDLERS,
    # first writer: api/mergequeue_add.py / mergequeue_run.py (services/mergequeue_events.py)
    **QUEUE_HANDLERS,
    # first writer: services/batchgate.py (the batch record of batched gates)
    **BATCH_HANDLERS,
    # first writer: services/installmanifest.py (an onboarding writer's run)
    **INSTALLMANIFEST_HANDLERS,
    # first writer: services/agent_smoke.py (a live smoke run)
    **AGENTSMOKE_HANDLERS,
    # first writer: api/probe.py (`ddflow probe`)
    **PROBE_HANDLERS,
    # first writer: services/procs/ledger.py (`ddflow procs`)
    **PROCS_HANDLERS,
    # first writer: services/away/window.py (`ddflow away`)
    **AWAY_HANDLERS,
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
