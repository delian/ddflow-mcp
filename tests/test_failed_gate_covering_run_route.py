"""A completion refused over a FAILED suite gate names the way out (Bc2afdc0431).

Operator 2026-11-24 ('No, keep failed gates blocking', D-completion-and-first-run-answers-
2026-11-24): the standing `complete_unavailable` rule is NOT widened to a failed unit_tests. What
was missing was the words: an item whose branch is merged has no worktree to re-run in and looped
through claim and release. The refusal says a failed gate is not covered by that rule and names
the covering-run route: `ddflow ci run --ref <item> --full` on a clean tree (or the canary
worker); for ci that run records the gate itself, for unit_tests `gate run <item> unit_tests`
then settles through it.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ddflow.services import gate_accept as GA


def _item(outcome: str, merged: str = "abc123"):
    return SimpleNamespace(
        merged_sha=merged,
        gate_outcome=lambda g: outcome,
        gates={"unit_tests": SimpleNamespace(evidence={}, outcome=outcome)},
    )


@pytest.mark.parametrize("gate", ["unit_tests", "ci"])
def test_a_failed_suite_gate_on_a_merged_item_names_the_covering_run_route(gate):
    said = GA.next_step(_item("failed"), "T1", gate)
    assert "complete_unavailable" in said and "NOT cover" in said, said
    assert "ddflow ci run --ref T1 --full" in said and "canary" in said, said
    assert gate == "ci" or f"gate run T1 {gate}" in said, said


def test_other_outcomes_and_gates_say_nothing_new():
    assert GA.next_step(_item("passed"), "T1", "unit_tests") == ""
    assert GA.next_step(_item("failed"), "T1", "critic") == ""  # a review gate has its own blocker


def test_a_merged_item_is_not_told_to_re_run_it():
    said = GA.next_step(_item("failed"), "T1", "unit_tests")
    assert "re-run it" not in said, said
    assert "re-run it" in GA.next_step(_item("failed", merged=""), "T1", "unit_tests")


def test_a_merged_items_ci_is_settled_by_the_run_itself_not_by_a_gate_run():
    said = GA.next_step(_item("failed"), "T1", "ci")
    assert "records the ci gate itself" in said and "settles through" not in said, said
