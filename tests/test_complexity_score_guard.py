"""Regression coverage for relative imports in the planning estimate guard."""

from test_complexity_score import _planning_estimate_references


def test_guard_detects_a_relative_alias_in_the_tiny_metrics_module():
    source = '"""A gate metric."""\nfrom . import estimate as model\n'

    assert _planning_estimate_references(source, package="ddflow.services.metrics") == [2]
