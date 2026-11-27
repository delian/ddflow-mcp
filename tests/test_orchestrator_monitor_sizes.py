"""Bd9241bef77: `test_orchestrator_monitor.py` and `test_stop_protocol.py` passed the 30k file-size ratchet
(r-small-files). Each was split by concern; every module of both groups stays under the limit, and every test the
two files defined before the split is still defined, by name, in exactly one module of its group (this guard's own
module is not counted, so it cannot stand in for a lost test)."""

from __future__ import annotations

import ast
from pathlib import Path

from ddflow.config import Config

TESTS = Path(__file__).resolve().parent
LIMIT = Config().quality.max_file_bytes  # the r-small-files ratchet's limit

# The test functions each file defined before the split (Bd9241bef77), in their original order.
MONITOR = (
    "test_monitor_recovers_then_completes_then_fills",
    "test_monitor_recover_names_the_reason",
    "test_b92_autonomous_recover_claims_and_revalidates_the_preserved_work",
    "test_b92_foreign_expired_lease_uses_its_executable_measured_adoption",
    "test_b92_dirty_recovery_block_outranks_capacity_metadata",
    "test_b92_same_holder_report_policy_gets_an_approval_route",
    "test_b92_item_id_is_one_safe_argv_element_in_every_cli_branch",
    "test_b92_item_repo_text_never_replaces_the_actual_target",
    "test_b92_foreign_expired_lease_adopts_via_the_exact_mcp_payload",
    "test_b92_unmarked_ttl_lapsed_adoption_spends_resume_budget",
    "test_b92_dirty_foreign_lapsed_lease_is_manual_not_an_adopt_loop",
    "test_b92_foreign_safety_does_not_downgrade_controller_owned_recovery",
    "test_monitor_complete_keeps_the_merged_sha",
    "test_monitor_fill_offers_the_bug_before_the_generic_item",
    "test_merged_interrupted_item_is_completed_not_recovered",
    "test_recover_orders_same_tier_items_by_priority",
    "test_b92_clean_paused_work_is_a_resume_not_a_raw_fill",
    "test_b92_dispatch_turns_real_clean_pause_into_executable_resume",
    "test_b92_dispatch_phase_does_not_leak_unrelated_monitor_actions",
    "test_b92_dispatch_item_scope_is_derived_before_the_bounded_action_cap",
    "test_b92_all_pending_approvals_on_one_item_are_surfaced",
    "test_b92_item_scope_is_ready_before_the_global_cap_cut",
    "test_b92_resume_budget_decrements_from_real_pause_resume_attempts",
    "test_b92_unclean_pause_reclaims_consume_the_same_durable_budget",
    "test_b92_zero_action_budget_keeps_question_and_named_unavailable",
    "test_b92_zero_global_budget_withholds_start_even_when_its_fill_row_is_omitted",
    "test_b92_task_scope_includes_ready_children",
    "test_b92_recovery_waits_instead_of_exceeding_an_occupied_slot",
    "test_b92_two_recoveries_share_one_free_slot",
    "test_b92_monitor_does_not_duplicate_recovery_when_admission_revisits_interrupted",
    "test_b92_overlapping_recovery_globs_are_serialized",
    "test_b92_recovery_respects_ordinary_vs_reserved_slots",
    "test_b92_live_resource_shortfall_blocks_recovery_under_both_policies",
    "test_b92_reserved_claims_clamp_ordinary_share",
    "test_b92_same_pass_recovery_resources_are_allocated",
    "test_b92_merged_completion_is_not_blocked_by_live_globs",
    "test_b92_no_worktree_recovery_uses_a_free_flight_slot",
    "test_b92_pending_question_withholds_its_raw_start_but_stays_exact",
    "test_b92_item_scoped_lower_priority_fill_is_not_cut_by_unrelated_work",
    "test_b92_zero_resume_cap_withholds_start_without_prior_acquisition",
    "test_b92_waiter_reserved_item_is_not_an_actionable_fill",
    "test_b92_pending_question_does_not_consume_an_independent_scheduling_slot",
    "test_b92_full_parallel_slots_do_not_hide_pending_question",
    "test_b92_pending_approval_is_an_exact_question_not_a_claim",
    "test_b92_scoped_monitor_does_not_leak_pending_decisions",
    "test_b92_merged_item_completes_despite_a_stale_pending_approval",
    "test_b92_expired_approval_does_not_create_an_endless_wait",
    "test_b92_zero_resume_budget_is_an_explicit_operator_unavailable_question",
    "test_b92_zero_budget_question_names_each_exact_operation",
    "test_b92_unavailable_recovery_does_not_spend_an_independent_action_slot",
    "test_b92_live_peer_pause_is_never_reclaimed",
    "test_b92_stale_pause_keeps_a_bounded_claim_revalidation",
    "test_b92_stale_no_worktree_pause_keeps_an_executable_claim",
    "test_b92_stale_worktree_pause_executes_its_claim_and_spends_budget",
    "test_b92_stop_handoff_does_not_resume_an_unclean_checkpoint",
    "test_b92_stop_handoff_claims_a_stale_checkpoint_for_revalidation",
    "test_b92_missing_cleanliness_keys_do_not_hide_a_nonzero_unclean_count",
    "test_b92_bare_release_preserves_ttl_evidence_for_the_next_acquisition",
    "test_b92_metadata_only_retarget_does_not_hide_a_ttl_lapsed_attempt",
    "test_b92_late_foreign_renewal_cannot_hide_next_lapsed_acquisition",
    "test_b92_renewals_normalize_legacy_holder_identity",
    "test_b92_running_release_reclaims_spend_the_resume_budget",
    "test_b92_adopted_harness_worktree_requires_a_person_decision",
    "test_b92_zero_action_budget_preserves_a_live_exact_question",
)

STOP = (
    "test_pause_commits_the_work_and_hands_the_item_back",
    "test_the_wip_commit_message_is_the_knob",
    "test_a_clean_tree_pauses_without_a_commit",
    "test_pause_needs_a_note_and_changes_nothing_without_one",
    "test_another_agents_lease_is_not_paused",
    "test_an_item_with_no_lease_has_nothing_to_pause",
    "test_a_refused_commit_loses_nothing_and_still_hands_the_item_back",
    "test_a_conflicted_merge_is_never_committed_as_work",
    "test_a_detached_tree_commits_nothing_off_the_branch",
    "test_the_listing_cap_never_changes_what_is_reported_as_done",
    "test_a_tree_git_cannot_read_is_said_not_read_as_clean",
    "test_caches_are_not_committed_as_work",
    "test_a_claim_the_holder_took_over_from_a_crash_is_handed_back_open",
    "test_the_next_agent_is_told_first_and_gets_the_same_tree",
    "test_the_claim_text_repeats_the_note",
    "test_a_landed_or_finished_item_is_not_announced_as_paused",
    "test_a_reopened_item_does_not_repeat_an_old_note",
    "test_the_brief_bounds_what_it_lists",
    "test_everything_a_paused_item_says_is_fenced_as_data",
    "test_a_note_longer_than_the_budget_is_shortened_not_lost",
    "test_a_long_note_and_a_long_commit_refusal_still_leave_the_row",
    "test_no_field_can_push_a_row_out_of_the_block",
    "test_a_share_smaller_than_the_row_s_own_text_still_cuts",
    "test_the_note_is_redacted_like_any_logged_text",
    "test_stop_merges_and_completes_what_is_done_and_pauses_the_rest",
    "test_b92_standalone_pause_exposes_continuation_over_json_and_mcp",
    "test_b92_stop_returns_a_bounded_executable_continuation_for_paused_work",
    "test_b92_stop_surfaces_an_existing_approval_instead_of_resuming_past_it",
    "test_stop_says_what_it_did",
    "test_stop_never_lands_or_completes_over_an_unsettled_gate",
    "test_stop_pauses_a_done_item_with_uncommitted_work",
    "test_a_refused_merge_leaves_the_item_paused",
    "test_a_completion_refused_after_the_landing_is_still_a_note_not_a_running_item",
    "test_stop_from_inside_the_tree_does_not_delete_the_callers_directory",
    "test_an_item_lost_while_stopping_is_left_to_its_new_holder",
    "test_an_item_lost_while_its_gates_are_judged_is_left_too",
    "test_an_item_released_while_stopping_is_not_landed",
    "test_an_item_taken_before_its_completion_is_not_completed",
    "test_only_a_landing_of_this_stop_excuses_a_missing_lease",
    "test_a_landing_that_kept_the_lease_excuses_nothing",
    "test_a_lease_taken_during_a_slow_commit_is_not_released",
    "test_b92_pause_fallback_quotes_the_existing_item_for_inspection",
    "test_an_unreadable_tree_is_not_called_uncommitted_work",
    "test_a_contested_item_is_left_for_resolve_and_said",
    "test_a_phase_is_not_closed_by_stop",
    "test_auto_pauses_finished_work_too_and_lands_nothing",
    "test_stop_with_nothing_held_says_so",
    "test_stop_pushes_nothing",
    "test_stop_commits_the_event_log",
    "test_pause_works_over_mcp",
    "test_stop_is_reached_through_its_family_and_by_its_own_name",
    "test_the_rule_reaches_every_agent",
)

GROUPS = {"test_orchestrator_monitor": MONITOR, "test_stop_protocol": STOP}


def _modules(stem: str) -> list[Path]:
    found = [TESTS / f"{stem}.py", *TESTS.glob(f"{stem}_*.py")]
    return sorted(path for path in found if path.resolve() != Path(__file__).resolve())


def _tests(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    ]


def test_every_split_module_is_under_the_file_size_limit():
    for stem in GROUPS:
        for path in [*_modules(stem), Path(__file__)]:
            assert path.stat().st_size <= LIMIT, f"{path.name} is {path.stat().st_size} bytes"


def test_every_pre_split_test_is_still_defined_once_in_its_group():
    for stem, before in GROUPS.items():
        defined = [name for path in _modules(stem) for name in _tests(path)]
        missing = [name for name in before if name not in defined]
        twice = sorted({name for name in defined if defined.count(name) > 1})
        assert not missing, f"{stem}: lost in the split: {missing}"
        assert not twice, f"{stem}: defined in more than one module: {twice}"
