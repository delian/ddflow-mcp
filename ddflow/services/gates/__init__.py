"""Gates — the quality pipeline every task and every phase passes through.

A gate is one checkpoint with one outcome. Two kinds exist and the difference matters:

* a **command gate** has a shell command; ddflow runs it and the exit code decides;
* an **agent gate** has none, because the work is judgement an LLM does (research,
  a rubber-duck review, a bug hunt). ddflow cannot perform it, so it *demands the
  evidence* and records the agent's answer.

Agent gates are where a workflow usually rots, because "I reviewed it" costs nothing
to say. Three rules push back:

1. **UNAVAILABLE is an outcome, not a synonym for pass.** A reviewer whose endpoint was
   down did not approve anything. It gets its own outcome, its own exit code, and it
   shows up in the completion report as a gap.
2. **Evidence is required for the gates listed in ``gates.evidence_required``.** A
   record with no command, no exit code and no output digest is rejected at the API
   boundary, so a gate cannot be passed by assertion.
3. **A different-family reviewer is checked, not trusted.** Same-family reviewers share
   the author's blind spots, so their agreement is not independent evidence. The runner
   knows which family produced each review and reports when they all match the author.

Exit-code vocabulary, uniform across every ddflow command:
``0`` healthy · ``1`` real failure · ``2`` could not run / nothing to do · ``3``
coordination refused. ``2`` is never collapsed into ``0``; "no data" is reported, never
treated as "no problem".
"""

# The gate machinery lives one module per area in this package (B-uni-splits); the public
# functions and classes are
# re-exported, so `from ddflow.services import gates as G; G.run_command_gate(...)` keeps
# working. A REBINDING is not shared: each function reads names from its own module, so to
# replace a helper or a constant in a test, patch the module that defines it
# (`gates.evidence.MAX_UNTRACKED_HASHED`), not this package.

from __future__ import annotations

from .baseline import (  # noqa: F401
    auto_decision,
    cache_load,
    cache_signatures,
    cache_snapshot,
    cache_store,
    check_split,
    only_tests_failed,
    read_full,
    test_check,
    test_files_of,
    write_full,
)
from .baseline_red import bug_id, candidate_ids, leaked_by_env, on_base, reason_text  # noqa: F401
from .baseline_sig import echo_within, failure_sig, is_container_repr, uncompared_why  # noqa: F401
from .branch_held import Started, hold_ci_run, hold_tree, off_branch, tree_at_start, untested  # noqa: F401
from .cancel import (  # noqa: F401
    Owner,
    Stopped,
    cancellable,
    cancelled_by,
    not_the_owner,
    run_owner,
    stop,
    why_ended,
)
from .deferred_outcome import (  # noqa: F401
    RED_PROOF_GATE,
    awaits_deferred_run,
    awaits_red_proof_run,
    cut_counts,
    cut_reason,
    gates_to_settle,
    is_deferred,
    leaves_suite_to_run,
    narrowed_reason,
    settle_deferred,
    settle_unit_tests,
    settled_by_run,
    unchosen_reason,
)
from .defs import (  # noqa: F401
    DEFAULT_GATES,
    GateDef,
    command_provenance,
    inert_requirements,
    load_gates,
    pipeline_for,
    pipelined,
    pipelines,
    required_gates,
)
from .drift import gate_config_drift  # noqa: F401
from .evidence import (  # noqa: F401
    FINGERPRINT_EXCLUDE,
    LEGACY_CLEAN,
    MAX_UNTRACKED_HASHED,
    UNLISTED,
    TreeEntries,
    commit_source_tree,
    commit_tree_entries,
    content_id,
    diff_stat,
    differing_paths,
    digest,
    head_of,
    is_tree,
    moved_past,
    normal_fingerprint,
    recorded_content,
    source_tree,
    split_identity,
    superseded_by,
    tree_being_completed,
    tree_fingerprint,
    tree_identity,
    worktree_entries,
)
from .failed_gate import (  # noqa: F401
    checks_without_result,
    failed_ci_blockers,
    file_of_test,
    left_out,
    skip_over_failure_refusal,
    skipped_after_failure,
    typed_by_hand,
    unanswered_failure,
    unanswered_tests,
)
from .failed_review import (  # noqa: F401
    failed_review_blockers,
    standing_failure,
    unresolved_review_failure,
)
from .hand_approve import approve, record  # noqa: F401
from .handover import (  # noqa: F401
    KeptResult,
    drop_result,
    hand_over,
    keep_result,
    preload,
    recorded_outcome,
    renew_fresh,
    result_pending,
    taken_up_result,
)
from .handrecord import hand_record  # noqa: F401
from .kill_facts import (  # noqa: F401
    Watch,
    capturing,
    child_kill,
    child_kill_evidence,
    enabled,
    owner_alive,
    sender_facts,
    supported,
    terminated_evidence,
    unknown_sender,
)
from .kinds import (  # noqa: F401
    BOILERPLATE,
    EVIDENCE_FORMS,
    KINDS,
    REPORT_KEYS,
    DiffPaths,
    bare,
    evidence_forms,
    evidence_problems,
    gate_applies,
    kind_pipeline,
    kind_pipelines,
    not_applicable,
    record_owner,
)
from .measured import (  # noqa: F401
    Order,
    check_order,
    gates_ahead_of,
    measure_tree,
    order_note,
    record_measured,
    record_merge,
)
from .mutation import (  # noqa: F401
    REGRESSION_COULD_NOT_RUN,
    REGRESSION_FAILS_ON_FIX,
    REGRESSION_PASSES_ON_PREFIX,
    REGRESSION_VERIFIED,
    MutationResult,
    verify,
    verify_regression_test,
)
from .outcomes import (  # noqa: F401
    GateStatus,
    StaleNote,
    is_triageable,
    local_command_notes,
    lost_branch,
    on_refutation,
    refuted_line,
    refuted_passes,
    rounds_line,
    stale_evidence,
    stale_evidence_detail,
    status,
    triage_counts,
    triage_line,
    untriaged_note,
)
from .regression_collect import tree_provides  # noqa: F401
from .regression_diag import describe_run, load_snapshot  # noqa: F401
from .regression_env import isolate_regression_code_roots  # noqa: F401
from .regression_later import (  # noqa: F401
    place_tests,
    support_files,
    verify_with_later_tests,
)
from .regression_run import NO_TEST_RAN, not_a_failure, not_a_pass  # noqa: F401
from .regression_testfix import (  # noqa: F401
    VERIFIED_BY_MUTATION,
    Tools,
    verify_test_only_fix,
)

# Last: it reads outcomes, failed_review and stale_head, which the imports above load.
from .review_debt import (  # noqa: F401
    ReviewFinding,
    classify_findings,
    exhausted_rounds_problem,
    fixed_by_commit,
)
from .reviewed_paths import (  # noqa: F401
    REVIEWED_PATHS_FIELD,
    ignorable,
    path_snapshot,
    snapshot_differing,
)
from .reviewers import (  # noqa: F401
    REVIEWER_GATES,
    family_for,
    family_name_of,
    family_of,
    family_of_name_or_value,
    git_state,
    git_state_change,
    independence_level,
    independence_tier,
    is_author_model,
    is_review,
    is_reviewer_gate,
    model_tier_of,
    review_tier,
    reviewer_gates,
    reviewer_independence,
    reviewer_ran,
    router_set,
    run_watching_git,
    tier_notes,
)
from .rounds import (  # noqa: F401
    delta_rounds,
    full_rounds,
    kept_copy,
    rounds_used,
    settled_pass,
    uncharged_rounds,
)
from .runner import (  # noqa: F401
    KEEP_RUN_LOGS,
    OUTPUT_TAIL_CHARS,
    RUNS_DIR,
    Classified,
    capture_test_durations,
    classify_exit,
    command_layer_evidence,
    output_evidence,
    run_command_gate,
    run_log_writer,
)
from .running import (  # noqa: F401
    Marker,
    RunTerminated,
    UnreadableMarker,
    claim_started,
    clear_started,
    dead_runs,
    gate_run_for_pid,
    in_flight,
    live_run,
    live_run_any,
    live_runs,
    mark_started,
    running_since,
    span_s,
    start_lock,
    terminating,
    unproven_run,
)
from .scoped import ScopeRefused, applies, contained, owner_of, run_contained  # noqa: F401
from .skip_followup import (  # noqa: F401
    file_for_skip,
    open_followup,
    owed_for,
    record_side_effect,
    settle,
    settle_completed,
)
from .stale_head import (  # noqa: F401
    fresh_gates,
    moved_since,
    rerun_gates,
    stale_gate_blockers,
    tested_head,
)
from .testcmd import (  # noqa: F401
    MAX_SUMMARY_LINES,
    Runner,
    counts_of,
    coverage_of,
    declares_xdist,
    detect,
    file_text,
    last_count_line,
    parallel_test_advice,
    runs_pytest_serially,
    suggested_test_command,
    summary_lines,
    uses_pytest,
)
from .unanswered import (  # noqa: F401
    is_round,
    settled_over_failure,
    unanswered_failures,
    why_unanswered,
)
from .working_files import (  # noqa: F401
    hash_ids,
)
