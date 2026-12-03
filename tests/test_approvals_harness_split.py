"""The approval harness split preserves its import and test-node surfaces (r-small-files)."""

from __future__ import annotations

import ast
from pathlib import Path

from ddflow.services.approvals import harness as H

MAX_SOURCE_CHARS = 20_000
PKG = Path(H.__file__).parent
TEST_MODULES = (
    "test_approvals_harness.py",
    "test_approvals_harness_native.py",
    "test_approvals_harness_native_orders.py",
    "test_approvals_native_storage.py",
    "test_approvals_harness_session.py",
    "test_approvals_harness_cli.py",
)
DEFINED = """
    TOOL CODEX_WORK_QUESTION CODEX_REPLY_START CODEX_REPLY_END CODEX_QUESTION_KEY_FIELDS WAITING
    VIA LEVEL TYPED_PROOF GRADE_T3_CHAT KNOB_T3 WINDOW_CHOICE_HOURS WINDOW_CHOICE_POLICY TYPED
    Attested _SessionStore _forbidden chat_t3 typed_t3 labels window_label _canon_of _generic
    _outcome _surfaced_question payload _resolved _dirs _transcript_roots _native_tools _files
    _is_sqlite _fallback_stores _store_candidates _session_stores _text _stat_key _lines
    _lines_cached _answers_of _note_uses _note_results _answers_cached _json_field _codex_replies
    _codex_answer _note_codex scan _human_text _typed_of _typed_cached scan_typed _session_answer
    _question_parts _question_parts_cached scan_session_store find_all find _declares_native_operation
    _native_proof_owners _proves verify t3_refusal attest attest_pending E harnessreg read_only_rows
    KILO_DB KILO_TOOL scan_kilo _kilo_dbs _kilo_answer _kilo_question_parts
    _kilo_question_parts_cached
""".split()
ORIGINAL_TESTS = """
    test_codex_work_question_reply_is_bound_to_the_native_call
    test_an_operation_prefix_does_not_turn_an_ordinary_result_into_native_evidence
    test_a_session_proof_cannot_impersonate_a_declared_native_operation
    test_native_and_ordinary_answers_keep_transcript_order_without_timestamps
    test_multiple_native_owners_keep_their_transcript_order
    test_old_codex_reply_proof_is_not_accepted_under_another_registered_harness
    test_a_legacy_proof_does_not_invent_a_missing_operation_namespace
    test_the_payload_is_the_rendered_text_with_three_labelled_options_for_a_generic_request
    test_a_non_generic_request_offers_no_standing_window_choice
    test_the_window_choice_approves_and_enables_the_standing_window
    test_an_answer_in_the_transcript_approves_and_the_agent_spends_it
    test_a_deny_label_denies
    test_only_the_two_labels_count
    test_what_the_agent_says_is_not_an_answer
    test_a_row_that_is_not_the_harnesss_shape_is_refused
    test_an_answer_to_another_request_cannot_be_replayed
    test_the_channel_can_be_turned_off_and_never_reaches_a_t3_verb
    test_the_level_is_believed_only_while_the_transcript_still_holds_the_answer
    test_ask_and_attest_over_the_cli
    test_a_later_duplicate_answer_does_not_undo_a_recorded_one
    test_ask_refuses_a_verb_that_chat_can_never_approve
    test_a_kilo_question_answer_attests_and_the_agent_spends_it
    test_project_session_store_override_replaces_the_shipped_default
    test_configured_sqlite_fallback_requires_a_declared_store_filename
    test_configured_alias_reads_only_the_declared_store
    test_a_configured_declared_path_keeps_its_descriptor_owner
    test_a_superseded_store_cannot_be_reassigned_to_another_harness
    test_an_ambiguous_declared_store_is_unavailable
    test_a_kilo_deny_label_denies
    test_a_kilo_text_part_is_not_an_answer
    test_a_kilo_uncompleted_question_is_not_an_answer
    test_a_malformed_kilo_part_does_not_crash
    test_a_kilo_answer_to_another_request_cannot_be_replayed
    test_a_kilo_question_answer_never_satisfies_a_t3_verb
    test_a_kilo_answer_holds_only_while_the_part_is_there
    test_the_newest_answer_across_both_channels_wins
    test_an_answer_in_kilo_to_the_canonical_ask_is_auto_attested_to_approved
    test_auto_attest_leaves_a_request_without_an_answer_pending
    test_a_free_text_question_answered_in_kilo_is_auto_attested
    test_a_multiple_choice_question_answered_in_kilo_is_auto_attested
    test_attest_all_over_the_cli_auto_attests
    test_attest_with_no_id_and_no_all_is_refused_not_a_misdispatch
    test_attest_all_with_a_positional_id_is_refused
    test_attest_all_reports_a_refused_request_beside_an_attested_one
    test_harness_imports_no_http_roots_and_holds_no_http_home_entry
""".split()


def test_every_old_import_name_still_resolves():
    assert [name for name in DEFINED if not hasattr(H, name)] == []
    assert set(DEFINED) <= set(dir(H))


def test_legacy_kilo_names_resolve_from_the_single_descriptor_store(monkeypatch):
    monkeypatch.setattr(
        H.harnessreg,
        "session_stores",
        lambda root=None: (
            H.harnessreg.TranscriptStore("custom", "~/fixture/custom.db", "custom_tool"),
        ),
    )
    stores = H.harnessreg.session_stores()
    assert len(stores) == 1
    assert H.KILO_DB == stores[0].path
    assert H.KILO_TOOL == stores[0].question_tool
    assert callable(H.scan_kilo)
    assert callable(H._kilo_dbs)
    assert H._kilo_answer({"status": "completed", "questions": []}, "q?") == ""
    assert callable(H._kilo_question_parts)
    cached = H._kilo_question_parts_cached
    assert cached.cache_info().maxsize == 32 == H._question_parts_cached.cache_info().maxsize
    cached.cache_clear()


def test_the_old_module_is_gone_and_every_source_part_is_small():
    assert PKG.name == "harness" and not (PKG.parent / "harness.py").exists()
    for part in PKG.glob("*.py"):
        assert len(part.read_text("utf-8")) < MAX_SOURCE_CHARS, part.name


def test_every_original_test_function_survives_exactly_once():
    root = PKG.parents[3] / "tests"
    names = []
    for module in TEST_MODULES:
        tree = ast.parse((root / module).read_text("utf-8"), filename=module)
        names.extend(
            n.name
            for n in tree.body
            if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name.startswith("test_")
        )
    assert [name for name in ORIGINAL_TESTS if names.count(name) != 1] == []
    assert len(names) == len(set(names))
    assert len(ORIGINAL_TESTS) == 45
