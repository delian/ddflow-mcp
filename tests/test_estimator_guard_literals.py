"""Regression proof for string expressions in the planning estimate guard."""

from test_complexity_score import _planning_estimate_references


def test_guard_detects_a_concatenated_import_path():
    source = 'import importlib\nmodel = importlib.import_module("ddflow.core." + "complexity")\n'

    assert _planning_estimate_references(source, package="ddflow.services.gates") == [2]


def test_guard_detects_an_interpolated_import_path():
    source = (
        'import importlib\nname = "complexity"\n'
        'model = importlib.import_module(f"ddflow.core.{name}")\n'
    )

    assert _planning_estimate_references(source, package="ddflow.services.gates") == [3]


def test_guard_ignores_an_unrelated_interpolated_import_path():
    source = (
        'import importlib\nname = "review"\n'
        'module = importlib.import_module(f"ddflow.services.{name}.engine")\n'
    )

    assert _planning_estimate_references(source, package="ddflow.services.gates") == []
