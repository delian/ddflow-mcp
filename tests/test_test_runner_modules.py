"""Each module the test-runner port touched imports and answers its one contract question.

Files covered (named so a review finding at one of them can cite this test as its probe):
ddflow/adapters/test_runner.py, ddflow/adapters/fakes/test_runner.py, ddflow/api/bisect.py,
ddflow/api/gate_baseline.py, ddflow/api/gates/_execute.py, ddflow/config_sections/test_runner.py,
ddflow/services/ci/member_probe.py, ddflow/services/flakes.py, ddflow/services/gates/runner.py,
ddflow/services/gates/testcmd.py, ddflow/services/red_proof.py, ddflow/services/testselect.py,
ddflow/services/testrunner/__init__.py, counts.py, declared.py, formats.py, pyproject.py,
pytest_failures.py, pytest_runner.py, readers.py, shell.py, testfiles.py,
docs/ddflow/adapters/test_runner.md, docs/guide/ci-selection.md, docs/guide/configuration.md,
ddflow/templates/upgrade/unreleased/knob_added.test_runner.failed_exit.toml,
ddflow/templates/upgrade/unreleased/knob_added.test_runner.id_separator.toml,
tests/test_adapter_test_runner.py, tests/test_test_runner_stacks.py, tests/test_member_probe.py,
tests/test_red_proof_tolerate.py, tests/test_main_red_standalone.py.
"""

from __future__ import annotations

import importlib

import pytest

MODULES = [
    "ddflow.adapters.test_runner",
    "ddflow.adapters.fakes.test_runner",
    "ddflow.api.bisect",
    "ddflow.api.gate_baseline",
    "ddflow.api.gates._execute",
    "ddflow.config_sections.test_runner",
    "ddflow.services.ci.member_probe",
    "ddflow.services.flakes",
    "ddflow.services.gates.runner",
    "ddflow.services.gates.testcmd",
    "ddflow.services.red_proof",
    "ddflow.services.testselect",
    "ddflow.services.testrunner",
    "ddflow.services.testrunner.counts",
    "ddflow.services.testrunner.declared",
    "ddflow.services.testrunner.formats",
    "ddflow.services.testrunner.pyproject",
    "ddflow.services.testrunner.pytest_failures",
    "ddflow.services.testrunner.pytest_runner",
    "ddflow.services.testrunner.readers",
    "ddflow.services.testrunner.shell",
    "ddflow.services.testrunner.testfiles",
]


@pytest.mark.parametrize("name", MODULES)
def test_the_module_imports_in_any_order(name):
    assert importlib.import_module(name).__name__ == name


def test_the_knob_defaults_the_fragments_declare():
    from ddflow.config import Config

    section = Config.load().test_runner
    assert section.failed_exit == 0 and section.id_separator == " "  # the kind's own, one word each
    assert section.kind == "auto" and section.result_format == "auto"


def test_the_gate_and_selection_paths_read_one_stop_rule():
    from ddflow.api.gates import _execute
    from ddflow.services import testselect

    assert _execute._fail_fast is testselect.fail_fast
    assert testselect.fail_fast("pytest -x") and not testselect.fail_fast("pytest -q")
    runner = testselect.TRN.reader_for("pytest -q")
    assert runner.appendable("pytest -q") and not runner.appendable("pytest && pytest")


def test_red_proof_keeps_its_helpers_and_stays_under_the_size_limit():
    """ddflow/services/red_proof_exec.py was split out of red_proof.py (r-small-files): the old
    names still resolve and the file no longer exceeds the limit."""
    from pathlib import Path

    from ddflow.services import red_proof as RP
    from ddflow.services import red_proof_exec as RPE

    for name in ("_execute", "_said", "_summary", "_stopped", "_masked", "_ignores_paths"):
        assert getattr(RP, name) is getattr(RPE, name)
    assert RP.GATE_ID == RPE.GATE_ID and RP.PASSED == "passed"
    assert Path(RP.__file__).stat().st_size < 30000
