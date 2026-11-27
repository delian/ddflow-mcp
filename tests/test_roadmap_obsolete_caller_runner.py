"""Real runner rechecks and pytest-result parsing for obsolete baseline-red bugs.

Each test id gets its own verdict from a scratch checkout of the base it was filed against. A skip,
error, deselection, empty collection, missing summary, or non-pytest gate is never read as a pass.
"""

from __future__ import annotations

import sys

from conftest import run_cli
from test_roadmap_obsolete_caller_helpers import GREEN_ID, RED_ID, SUMMARY, _git, _project


def test_the_runner_reports_a_passing_red_with_the_base_commit(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    sha = _project(repo)
    with RO.runner(repo, Config.load(repo), {"B-green": [GREEN_ID]}) as recheck:
        outcome = recheck("B-green", GREEN_ID)

    assert outcome.status == "passed"
    assert outcome.commit == sha


def test_the_runner_reports_a_still_failing_red_as_failed(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    with RO.runner(repo, Config.load(repo), {"B-red": [RED_ID, GREEN_ID]}) as recheck:
        red, green = recheck("B-red", RED_ID), recheck("B-red", GREEN_ID)

    assert red.status == "failed"
    assert green.status == "passed", "the run is not fail-fast: the green id did pass"


def test_a_test_the_base_no_longer_has_is_never_a_pass(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    gone = "tests/test_red.py::test_deleted"
    with RO.runner(repo, Config.load(repo), {"B-gone": [gone]}) as recheck:
        outcome = recheck("B-gone", gone)

    assert outcome.status == "unavailable"
    assert outcome.detail


def test_a_skipped_id_beside_a_parametrised_pass_is_never_a_pass(repo):
    """'2 passed, 1 skipped' for two named ids: the total alone would read as all passed."""
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    ids = ["tests/test_red.py::test_green", "tests/test_red.py::test_skipped"]
    text = SUMMARY + (
        "PASSED tests/test_red.py::test_green[a]\n"
        "PASSED tests/test_red.py::test_green[b]\n"
        "SKIPPED [1] tests/test_red.py:9: unconditional skip\n"
        "2 passed, 1 skipped in 0.1s\n"
    )

    def fake_run(_g, _where):
        return "passed", {"summary": ["2 passed, 1 skipped in 0.1s"], "output_text": text}

    with RO.runner(repo, Config.load(repo), {"B": ids}, run=fake_run) as recheck:
        green, skipped = (recheck("B", i) for i in ids)

    assert green.status == "unavailable", "a skip cannot be pinned to one id: no verdict"
    assert skipped.status == "unavailable"


def test_a_skipped_id_in_a_failing_run_is_never_a_pass(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    ids = [RED_ID, "tests/test_red.py::test_skipped"]

    def fake_run(_g, _where):
        text = SUMMARY + f"SKIPPED [1] tests/test_red.py:9: skip\nFAILED {RED_ID} - assert False\n"
        return "failed", {"failed_tests": [RED_ID], "output_text": text}

    with RO.runner(repo, Config.load(repo), {"B": ids}, run=fake_run) as recheck:
        red, skipped = (recheck("B", i) for i in ids)

    assert red.status == "failed"
    assert skipped.status == "unavailable"


def test_without_a_unit_tests_gate_the_recheck_is_unavailable_not_a_pass(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    run_cli(repo, "init")
    cfg = Config.load(repo)
    with RO.runner(repo, cfg, {"B": [GREEN_ID]}, gates={}) as recheck:
        outcome = recheck("B", GREEN_ID)

    assert outcome.status == "unavailable"
    assert "unit_tests" in outcome.detail


def test_a_named_file_that_collects_nothing_is_never_a_pass_beside_a_passing_id(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    (repo / "tests" / "test_empty.py").write_text("# its tests were removed\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "empty test file")
    ids = ["tests/test_red.py::test_green", "tests/test_empty.py"]
    with RO.runner(repo, Config.load(repo), {"B": ids}) as recheck:
        green, empty = (recheck("B", i) for i in ids)

    assert green.status == "passed"
    assert empty.status == "unavailable"


def test_an_id_that_only_errors_on_the_base_is_no_verdict(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)

    def fake_run(_g, _where):
        return "failed", {
            "failed_tests": [GREEN_ID],
            "errored_tests": [GREEN_ID],
            "output_text": SUMMARY + f"ERROR {GREEN_ID} - fixture boom\n1 error in 0.1s\n",
        }

    with RO.runner(repo, Config.load(repo), {"B": [GREEN_ID]}, run=fake_run) as recheck:
        outcome = recheck("B", GREEN_ID)

    assert outcome.status == "unavailable"
    assert "ERROR" in outcome.detail


def test_ids_that_fail_only_together_still_fail(repo):
    """One run per bug: tests that interfere are rechecked as the red saw them."""
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    (repo / "tests" / "test_pair.py").write_text(
        "STATE = []\n\n\ndef test_a():\n    STATE.append(1)\n\n\n"
        "def test_b():\n    assert not STATE\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "interfering pair")
    ids = ["tests/test_pair.py::test_a", "tests/test_pair.py::test_b"]
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider -p no:randomly"
    run_cli(repo, "config", "--set", "gate.unit_tests.command", cmd)
    with RO.runner(repo, Config.load(repo), {"B": ids}) as recheck:
        a, b = (recheck("B", i) for i in ids)

    assert a.status == "passed"
    assert b.status == "failed"


def test_each_bug_costs_one_run_whatever_its_id_count(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    runs: list[str] = []

    def fake_run(g, _where):
        runs.append(g.command)
        return "passed", {"output_text": "PASSED x\n"}

    wanted = {"B1": [GREEN_ID, RED_ID, "tests/test_red.py"], "B2": [GREEN_ID]}
    with RO.runner(repo, Config.load(repo), wanted, run=fake_run) as recheck:
        for bug, ids in wanted.items():
            for i in ids:
                recheck(bug, i)

    assert len(runs) == 2
    assert all(c.endswith(" -rA") for c in runs)


def test_a_second_recheck_on_an_unchanged_base_still_reads_its_results(repo):
    """plan then run: the gate result cache must not hand back a run without its output."""
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    run_cli(repo, "config", "--set", "resultcache.enabled", "true")
    cfg = Config.load(repo)
    outcomes = []
    for _ in range(2):
        with RO.runner(repo, cfg, {"B": [GREEN_ID]}) as recheck:
            outcomes.append(recheck("B", GREEN_ID).status)

    assert outcomes == ["passed", "passed"]


def test_a_skip_in_a_named_file_keeps_the_file_id_from_passing(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    ids = ["tests/test_red.py"]
    text = SUMMARY + (
        "PASSED tests/test_red.py::test_green\nSKIPPED [1] tests/test_red.py:12: needs db\n"
    )

    def fake_run(_g, _where):
        return "passed", {"output_text": text}

    with RO.runner(repo, Config.load(repo), {"B": ids}, run=fake_run) as recheck:
        outcome = recheck("B", ids[0])

    assert outcome.status == "unavailable"
    assert "SKIPPED" in outcome.detail


def test_a_pass_lookalike_printed_by_a_test_is_not_a_result(repo):
    """Only pytest's short test summary counts, not status-shaped lines a test printed."""
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    skipped = "tests/test_red.py::test_skipped"
    printed = f"PASSED {skipped}\n"
    summary = SUMMARY + "SKIPPED [1] tests/test_red.py:9: skip\n1 skipped in 0.1s\n"

    def fake_run(_g, _where):
        return "passed", {"output_text": printed + summary}

    def no_summary(_g, _where):
        return "passed", {"output_text": printed}

    for run in (fake_run, no_summary):
        with RO.runner(repo, Config.load(repo), {"B": [skipped]}, run=run) as recheck:
            assert recheck("B", skipped).status == "unavailable"


def test_a_skip_reported_from_another_file_still_blocks_a_file_id(repo):
    """pytest names the frame that called skip (a conftest, a helper), not the test's file."""
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    text = SUMMARY + (
        "PASSED tests/test_red.py::test_green\nSKIPPED [1] tests/conftest.py:8: needs db\n"
    )

    def fake_run(_g, _where):
        return "passed", {"output_text": text}

    with RO.runner(repo, Config.load(repo), {"B": ["tests/test_red.py"]}, run=fake_run) as rc:
        assert rc("B", "tests/test_red.py").status == "unavailable"


def test_a_result_reason_mentioning_the_header_does_not_restart_the_summary(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    text = SUMMARY + (
        f"FAILED {RED_ID} - AssertionError: short test summary info missing\nPASSED {GREEN_ID}\n"
    )

    def fake_run(_g, _where):
        return "failed", {"output_text": text, "failed_tests": [RED_ID]}

    with RO.runner(repo, Config.load(repo), {"B": [RED_ID]}, run=fake_run) as rc:
        assert rc("B", RED_ID).status == "failed"


def test_a_file_id_is_never_a_pass_when_the_run_deselected_tests(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    text = SUMMARY + f"PASSED {GREEN_ID}\n= 1 passed, 1 deselected in 0.1s =\n"

    def fake_run(_g, _where):
        return "passed", {"output_text": text, "summary": ["1 passed, 1 deselected in 0.1s"]}

    with RO.runner(repo, Config.load(repo), {"B": ["tests/test_red.py"]}, run=fake_run) as rc:
        outcome = rc("B", "tests/test_red.py")

    assert outcome.status == "unavailable"
    assert "deselected" in outcome.detail


def test_a_parameter_skipped_or_deselected_beside_a_passing_one_is_no_verdict(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    tails = (
        "SKIPPED [1] tests/test_red.py:3: needs db\n",
        "= 1 passed, 1 deselected in 0.1s =\n",
    )
    for tail in tails:
        text = SUMMARY + f"PASSED {GREEN_ID}[a]\n" + tail

        def fake_run(_g, _where, text=text):
            return "passed", {"output_text": text}

        with RO.runner(repo, Config.load(repo), {"B": [GREEN_ID]}, run=fake_run) as rc:
            assert rc("B", GREEN_ID).status == "unavailable"


def test_a_bug_filed_against_another_base_is_rechecked_on_that_base(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    _git(repo, "branch", "release")  # release keeps the red test
    (repo / "tests" / "test_red.py").write_text("def test_red():\n    assert True\n")
    _git(repo, "commit", "-qam", "red fixed on main only")
    wanted = {"B-main": [RED_ID], "B-release": [RED_ID]}
    bases = {"B-main": "main", "B-release": "release"}
    with RO.runner(repo, Config.load(repo), wanted, bases=bases) as recheck:
        on_main, on_release = recheck("B-main", RED_ID), recheck("B-release", RED_ID)

    assert on_main.status == "passed"
    assert on_release.status == "failed"
    assert on_release.commit == _git(repo, "rev-parse", "release")


def test_a_unit_tests_gate_with_no_command_never_runs_a_recheck(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config
    from ddflow.services.gates.defs import load_gates

    run_cli(repo, "init")
    (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_red.py").write_text("def test_green():\n    pass\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "a pytest project with no unit_tests command")
    cfg = Config.load(repo)
    gates = load_gates(repo, cfg)
    assert not gates["unit_tests"].is_command_gate
    ran: list[str] = []

    def fake_run(g, _where):
        ran.append(g.command)
        return "passed", {}

    with RO.runner(repo, cfg, {"B": [GREEN_ID]}, gates=gates, run=fake_run) as recheck:
        outcome = recheck("B", GREEN_ID)

    assert outcome.status == "unavailable" and "no unit_tests command" in outcome.detail
    assert ran == []


def test_a_configured_non_pytest_command_is_never_swapped_for_pytest(repo):
    from ddflow.api import roadmap_obsolete as RO
    from ddflow.config import Config

    _project(repo)
    (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\ntestpaths = ['tests']\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "the base declares pytest")
    run_cli(repo, "config", "--set", "gate.unit_tests.command", "make test")
    ran: list[str] = []

    def fake_run(g, _where):
        ran.append(g.command)
        return "passed", {}

    with RO.runner(repo, Config.load(repo), {"B": [GREEN_ID]}, run=fake_run) as recheck:
        outcome = recheck("B", GREEN_ID)

    assert outcome.status == "unavailable" and "does not run pytest" in outcome.detail
    assert ran == []
