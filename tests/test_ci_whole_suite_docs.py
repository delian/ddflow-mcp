"""DG-ci-whole-suite-docs: the ways to run a whole-suite ci are written down, with the one that
does not leak into the suite's own tests."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

ROOT = Path(__file__).resolve().parents[1]


def test_the_ci_help_lists_the_three_ways_and_the_safe_one(repo):
    code, out, err = run_cli(repo, "ci", "--help")
    text = " ".join((out + err).split())
    assert code == 0
    assert "ddflow ci run --ref <item> --full" in text
    assert "ci.tests_scope" in text
    assert "DDFLOW_CI_TESTS_SCOPE" in text
    assert "inherited by the tests" in text


def test_ci_run_and_gate_run_help_point_to_the_whole_suite_route(repo):
    code, out, err = run_cli(repo, "ci", "run", "--help")
    assert code == 0 and "ddflow ci run --ref <item> --full" in " ".join((out + err).split())
    code, out, err = run_cli(repo, "gate", "run", "--help")
    text = " ".join((out + err).split())
    assert code == 0
    assert "ddflow ci run --ref <id> --full" in text
    assert "Running the whole suite in ci" in text


def test_the_guide_has_the_whole_suite_ci_section():
    text = " ".join((ROOT / "docs" / "guide" / "contributing.md").read_text("utf-8").split())
    assert "Running the whole suite in ci" in text
    for needle in (
        "ddflow ci run --ref <item> --full",
        "ci.tests_scope",
        "DDFLOW_CI_TESTS_SCOPE=full",
        "gate run <id> ci",
        "gates.unit_tests_scope",
    ):
        assert needle in text, needle
