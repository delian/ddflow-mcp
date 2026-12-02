"""Regression proof for string expressions in the planning estimate guard."""

from test_complexity_score import _planning_estimate_references


def test_guard_detects_a_concatenated_import_path():
    source = 'import importlib\nmodel = importlib.import_module("ddflow.core." + "complexity")\n'

    assert _planning_estimate_references(source, package="ddflow.services.gates") == [2]
