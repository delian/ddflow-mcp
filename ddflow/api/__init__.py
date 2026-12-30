"""The application layer: one typed entry point per operation, for both surfaces.

`surfaces/mcp.py` reached `surfaces/cli.py` — a protocol adapter depending on a
presentation layer — and the edge was carried by **strings**. Typed MCP arguments were
flattened to argv, re-parsed by argparse, and the result recovered by scraping stdout
plus an exit code. Two costs are visible in the code itself:

* `mcp._opt(..., clearable=True)` exists only to rebuild the "absent vs empty"
  distinction argv erased. `ddflow_update(id="X", needs="")` silently did nothing while
  `ddflow update X --needs ""` cleared the field — and breaking a dependency cycle is
  exactly the operation that needs it, and the one the loop detector tells you to do.
  In a typed call `None` and `""` are simply different values and no helper is needed.
* `mcp._run_cli` swapped process-global `sys.stdout`/`sys.stderr` for every call — not
  reentrant, which forecloses concurrency in a server for a tool whose entire purpose is
  parallel agents. **Both are gone.** The migration completed on 2026-09-27: every one of
  the 63 tools dispatches through this layer, `ARGV_TOOLS_CEILING` is 0, and `_run_cli`
  was deleted with the last tool that needed it (B97). `surfaces/mcp.py` no longer imports
  `surfaces/cli.py` at all, so the latent `mcp <-> cli` cycle is structurally impossible
  rather than merely guarded.

Parity was held by ratchets where types would hold it structurally, and those ratchets
catch a *missing* flag, never a *changed encoding*.

**Migration, not a rewrite — and it is finished.** Each operation here is one a surface
used to implement inline, moved one family at a time across twelve slices, each with its
own mutation-verified probes. `ARGV_TOOLS_CEILING` went 62 -> 0 and may never rise: a new
tool goes through this layer. A big-bang port of ~60 commands would have been one
unreviewable change against a suite that cannot tell which half broke.

Every function takes plain values and returns an `Outcome` — one description of a
result, from which both the machine view (`data`) and the human view are derived. It is
never both surfaces describing the same thing independently, which is the shape that
produced the bug still commented in `cmd_complete`: a coverage gap printed in human
mode only, invisible to the agent reading JSON that most needed it.
"""

from __future__ import annotations

from typing import Any

from ..core import light_start

# Skipped only while the console script is still reading its command line (`core.light_start`): a start
# that ends in `--help` or a usage error needs none of it. `light_start.full()` runs this file again.
if not light_start.light:
    from ..services import completion_shell as completion_scripts

    # Service helpers the surfaces reach only through this package (surfaces-through-api):
    # `output_budget` caps a prose answer for an agent, `completion_kinds` names an argument's
    # completion value kind, `completion_scripts` serves the shell activation script. Imported
    # here, so a surface never imports `ddflow.services` directly.
    from ..services import output_budget
    from ..services.completion import kinds as completion_kinds

    # Re-exported so `api.progress(...)` keeps working after the split. The surfaces reach
    # this layer through the PACKAGE (`_api().progress`), never through a family module, so
    # moving an operation between families is not a breaking change.
    from ._base import _load
    from ._dedupe import Answer as DedupeAnswer
    from ._dedupe import check_add as dedupe_check_add
    from .arch_deps import archdeps
    from .away import away as run_away
    from .briefing import agent_brief, brief_role
    from .cirun import ci_tool
    from .completion import completion_verdict
    from .controllers import controllers_view as lanes_controllers
    from .controllers import handoff as lanes_handoff
    from .controllers import retire as lanes_retire
    from .decisions import (
        decision_add,
        decision_applicable,
        decision_list,
        decision_search,
        decision_show,
        decision_supersede,
    )

    # Managed definitions (B-uni-def-records): the one write path every definition family
    # records through; its surfaces are B-uni-record-surface.
    from .defs import (
        def_list,
        def_merge,
        def_record,
        def_retire,
        def_show,
        def_supersede,
        def_update,
    )
    from .docs import run_docs
    from .export import export as export_documents
    from .export import export_list as export_list_documents
    from .export import export_tool
    from .firstcall import preamble as first_call_preamble
    from .flow import (
        flow_choose,
        flow_show,
        pr_checks,
        pr_status,
        pr_sync,
        pr_threads,
        promote_add,
        promote_deployed,
        promote_status,
        version_cut,
        version_lint,
        version_show,
    )
    from .gates import Evidence as GateEvidence
    from .gates import cancel as gate_cancel
    from .gates import list_gates as gate_list
    from .gates import record as gate_record
    from .gates import run as gate_run
    from .gates import status as gate_status
    from .gates import verify as gate_verify
    from .harness import harness_view
    from .healthwatch import health
    from .items import (
        DEFAULT_PRIORITY,
        ItemEdit,
        phase_add,
        phase_close,
        phase_complete,
        resolve,
        split,
        task_add,
        update,
    )
    from .jobs import job_add, job_end, job_list, job_run
    from .knowledge import (
        Finding as ResearchFinding,
    )
    from .knowledge import (
        LessonDraft,
        bug_file_tasks,
        bug_fixed,
        bug_found,
        bug_invalid,
        bug_stopped_failing,
        bug_tag,
        dedupe_bugs,
        dupes,
        history,
        lesson_add,
        lesson_search,
        lesson_show,
        lessons_verify,
        link_record,
        memory_add,
        memory_forget,
        memory_list,
        recall,
        redact_recorded,
        research_add,
        session_adopt_orphans,
        session_decline,
        session_end,
        session_inbox,
        session_message,
        session_note,
        session_prompt,
        session_start,
        similar,
    )
    from .lane_assignment import lane_assign
    from .lane_foreign_ids import lane_foreign_id
    from .lane_views import lanes, lanes_watch
    from .lanes_owner import lanes_adopt, lanes_owners
    from .lanes_parking import split_text as split_park_text
    from .lifecycle import (
        DEFAULT_CHECK_RECOVERY,
        DEFAULT_NEXT_KIND,
        abandon,
        block,
        brief,
        claim,
        complete,
        heartbeat,
        next_lane,
        unblock,
    )
    from .lifecycle import merge as merge_item
    from .lifecycle import next_ as next_item
    from .lifecycle import release as release_item
    from .lifecycle import remove as remove_item
    from .lifecycle import wait as wait_item
    from .mergequeue_add import queue_add, queue_remove, queue_status
    from .mergequeue_run import queue_run
    from .metrics import run_metrics, variants_text
    from .model_cmds import model_show
    from .model_view import model_list, model_resolve
    from .onboard import onboard as onboard_run
    from .operations import (
        cadence,
        cleanup,
        external_sync,
        import_project,
        import_verify,
        pins,
        precommit,
        relevant_tests,
    )
    from .perf import run_perf_env, run_perf_ingest, run_perf_run
    from .perfreport import run_perf_report
    from .phases import phase_lift
    from .plan import plan_apply, plan_check, plan_confirm, plan_lint
    from .plan_request import plan_request_pack
    from .probe import probe as conflict_probe
    from .procs import procs as run_procs
    from .records import record_resource_listing, record_resource_read
    from .report import item_report, show_report
    from .reporting import (
        DEFAULT_RENDER_DIR,
        board,
        doctor,
        loops,
        progress,
        rebuild,
        recover,
        render,
        replay,
        show,
        show_many,
        status,
    )
    from .review import review as run_review
    from .review import reviewers_detect, reviewers_list
    from .review import triage as review_triage
    from .review_findings import show as review_show
    from .rules import (
        Rule,
        RuleDedupAnswer,
        rule_add,
        rule_dedup_check_dry_run,
        rule_get,
        rule_list,
        rule_remove,
        rule_search,
        rule_sync,
        rule_update,
    )
    from .safeguards import install as _install_safeguard

    # `run_review`, not `review`: a name re-exported here SHADOWS the submodule of the same
    # name, so `from ddflow.api import review` would bind the function and every
    # `review.reviewers_list` would raise `'function' object has no attribute`. Caught by
    # `test_no_reexport_shadows_a_submodule`, which exists because of this line.
    from .setup import (
        Adoption,
        ConfigEdit,
        Registration,
        companions_add,
        companions_verify,
        configure,
        help_topic,
        hooks,
        prompts,
        refuse_local_from_worktree,
        release_proposal,
        stale_server_facts,
        stale_server_note,
        upgrade,
        upgrade_notice,
        upgrade_start,
    )
    from .setup import companions as companions_list
    from .setup import setup as adopt_project
    from .submodules import submodules_view
    from .testrun import run_tests, show_run
    from .threads import cap_blas_threads
    from .verify import refuse_sweep_args, verify_sweep, verify_tool
    from .verify import verify as verify_item
    from .verify_filed import verify_filed as verify_filed_check
    from .viewers import phase_progress, view_list, view_read
    from .watch import watch as watch_target
    from .watch import watch_summary
    from .workflow import GateEdit as WorkflowGateEdit
    from .workflow import drop as workflow_drop
    from .workflow import gate as workflow_gate
    from .workflow import pipeline as workflow_pipeline
    from .workflow import show as workflow_show
    from .workflow_state import workflow_state as workflow_overview

    #: The safeguard kind is declared once the record package is whole: `api.safeguards` builds on
    #: it, so `api.records` cannot import it back (a module-level cycle).
    _install_safeguard()

__all__ = [
    "DEFAULT_CHECK_RECOVERY",
    "DEFAULT_NEXT_KIND",
    "DEFAULT_PRIORITY",
    "DEFAULT_RENDER_DIR",
    "Adoption",
    "ConfigEdit",
    "DedupeAnswer",
    "GateEvidence",
    "ItemEdit",
    "LessonDraft",
    "Registration",
    "ResearchFinding",
    "Rule",
    "RuleDedupAnswer",
    "WorkflowGateEdit",
    "_load",
    "abandon",
    "adopt_project",
    "agent_brief",
    "archdeps",
    "block",
    "board",
    "brief",
    "brief_role",
    "bug_file_tasks",
    "bug_fixed",
    "bug_found",
    "bug_invalid",
    "bug_stopped_failing",
    "bug_tag",
    "cadence",
    "cap_blas_threads",
    "ci_tool",
    "claim",
    "cleanup",
    "companions_add",
    "companions_list",
    "companions_verify",
    "complete",
    "completion_kinds",
    "completion_scripts",
    "completion_verdict",
    "configure",
    "conflict_probe",
    "decision_add",
    "decision_applicable",
    "decision_list",
    "decision_search",
    "decision_show",
    "decision_supersede",
    "dedupe_bugs",
    "dedupe_check_add",
    "def_list",
    "def_merge",
    "def_record",
    "def_retire",
    "def_show",
    "def_supersede",
    "def_update",
    "doctor",
    "dupes",
    "export_documents",
    "export_list_documents",
    "export_tool",
    "external_sync",
    "first_call_preamble",
    "flow_choose",
    "flow_show",
    "gate_cancel",
    "gate_list",
    "gate_record",
    "gate_run",
    "gate_status",
    "gate_verify",
    "harness_view",
    "health",
    "heartbeat",
    "help_topic",
    "history",
    "hooks",
    "import_project",
    "import_verify",
    "item_report",
    "job_add",
    "job_end",
    "job_list",
    "job_run",
    "lane_assign",
    "lane_foreign_id",
    "lanes",
    "lanes_adopt",
    "lanes_controllers",
    "lanes_handoff",
    "lanes_owners",
    "lanes_retire",
    "lanes_watch",
    "lesson_add",
    "lesson_search",
    "lesson_show",
    "lessons_verify",
    "link_record",
    "loops",
    "memory_add",
    "memory_forget",
    "memory_list",
    "merge_item",
    "model_list",
    "model_resolve",
    "model_show",
    "next_item",
    "next_lane",
    "onboard_run",
    "output_budget",
    "phase_add",
    "phase_close",
    "phase_complete",
    "phase_lift",
    "phase_progress",
    "pins",
    "plan_apply",
    "plan_check",
    "plan_confirm",
    "plan_lint",
    "plan_request_pack",
    "pr_checks",
    "pr_status",
    "pr_sync",
    "pr_threads",
    "precommit",
    "progress",
    "promote_add",
    "promote_deployed",
    "promote_status",
    "prompts",
    "queue_add",
    "queue_remove",
    "queue_run",
    "queue_status",
    "rebuild",
    "recall",
    "record_resource_listing",
    "record_resource_read",
    "recover",
    "redact_recorded",
    "refuse_local_from_worktree",
    "refuse_sweep_args",
    "release_item",
    "release_proposal",
    "relevant_tests",
    "remove_item",
    "render",
    "replay",
    "research_add",
    "resolve",
    "review_show",
    "review_triage",
    "reviewers_detect",
    "reviewers_list",
    "rule_add",
    "rule_dedup_check_dry_run",
    "rule_get",
    "rule_list",
    "rule_remove",
    "rule_search",
    "rule_sync",
    "rule_update",
    "run_away",
    "run_docs",
    "run_metrics",
    "run_perf_env",
    "run_perf_ingest",
    "run_perf_report",
    "run_perf_run",
    "run_procs",
    "run_review",
    "run_tests",
    "session_adopt_orphans",
    "session_decline",
    "session_end",
    "session_inbox",
    "session_message",
    "session_note",
    "session_prompt",
    "session_start",
    "show",
    "show_many",
    "show_report",
    "show_run",
    "similar",
    "split",
    "split_park_text",
    "stale_server_facts",
    "stale_server_note",
    "status",
    "submodules_view",
    "task_add",
    "unblock",
    "update",
    "upgrade",
    "upgrade_notice",
    "upgrade_start",
    "variants_text",
    "verify_filed_check",
    "verify_item",
    "verify_sweep",
    "verify_tool",
    "version_cut",
    "version_lint",
    "version_show",
    "view_list",
    "view_read",
    "wait_item",
    "watch_summary",
    "watch_target",
    "workflow_drop",
    "workflow_gate",
    "workflow_overview",
    "workflow_pipeline",
    "workflow_show",
]


def __getattr__(name: str) -> Any:
    """A name a light start has not loaded: load them all (`light_start.full`)."""
    if light_start.light and name in __all__:
        light_start.full()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
