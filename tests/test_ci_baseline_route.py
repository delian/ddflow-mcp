"""The route to a measured baseline is named where an agent meets it (Bceb05b8015).

`gate run <id> ci` measures whether a red ci's failing tests fail on the base too (a baseline-red
ci is recorded partial, and unit_tests then runs its selection behind it: d93dee75d7, 239a204f84).
`ddflow ci run` does not measure it and records the gate failed. The unit_tests refusal named only
"rerun ci", so agents re-ran `ci run` and never reached the measured partial.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from ddflow.api import cirun
from ddflow.services import archifaces as I
from ddflow.services import testscope


def test_cirun_running_gate_env_stays_at_two_read_sites():
    """B1c6ebc2f6a: this env interface cannot grow regardless of other interface failures."""
    census = I.scan(Path(__file__).resolve().parents[1])
    sites = [
        site
        for family in census.families
        if family.kind == "env" and family.family == cirun.IN_GATE_ENV
        for site in family.sites
        if site.path == "ddflow/api/cirun.py"
    ]
    assert len(sites) == 2


def _item(outcome: str) -> SimpleNamespace:
    return SimpleNamespace(id="T1", gates={"ci": SimpleNamespace(outcome=outcome, evidence={})})


def test_the_unit_tests_refusal_names_the_command_that_measures_the_baseline(monkeypatch):
    monkeypatch.setattr(testscope, "_pipeline", lambda cfg, it, tree: ["ci", "unit_tests"])
    why = testscope._ci_not_passed_here(None, _item("failed"), Path("."))
    assert "ddflow gate run T1 ci" in why, why
    assert "ddflow ci run" in why and "does not" in why, why
    assert "lint/build check fails" in why, why  # roborev 5269: no measurement then either


def test_ci_run_says_it_did_not_measure_the_baseline(monkeypatch):
    monkeypatch.delenv(cirun.IN_GATE_ENV, raising=False)  # the suite may run under `gate run ci`
    data = {"failing_ids": "blob", "failing_ids_note": "a check other than the tests also failed"}
    cirun._note_unmeasured_baseline("T1", data)
    assert "a check other than the tests also failed" in data["failing_ids_note"]
    assert "baseline not measured" in data["failing_ids_note"]
    assert "ddflow gate run T1 ci" in data["failing_ids_note"]


def test_no_baseline_note_without_failing_tests_or_an_item(monkeypatch):
    monkeypatch.delenv(cirun.IN_GATE_ENV, raising=False)
    data: dict = {}
    cirun._note_unmeasured_baseline("T1", data)
    assert "failing_ids_note" not in data
    data = {"failing_ids": "blob"}
    cirun._note_unmeasured_baseline("", data)
    assert "failing_ids_note" not in data


def test_no_baseline_note_under_gate_run_ci():
    data = {"failing_ids": "blob"}
    cirun._note_unmeasured_baseline("T1", data, in_ci_gate=True)
    assert "failing_ids_note" not in data


def test_a_failing_non_test_check_is_named_before_the_baseline_route(monkeypatch):
    """roborev 5267: gate run ci does not measure while a lint/build check fails beside tests."""
    monkeypatch.delenv(cirun.IN_GATE_ENV, raising=False)
    lint = SimpleNamespace(id="ruff check (CI: Lint)", ok=False, detail="")
    data = {"failing_ids": "blob"}
    cirun._note_unmeasured_baseline("T1", data, [lint])
    assert "fix the failing non-test check first" in data["failing_ids_note"], data
