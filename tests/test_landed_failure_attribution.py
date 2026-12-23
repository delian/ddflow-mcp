"""B-landed-check-wrong-commit: a later re-pin is not the repair of an older failure.

A repeatedly stale pin can go from red to green for unrelated reasons. ``--landed`` must
compare the failure on its first parent with the failure captured when the bug was filed,
not accept every red-to-green transition as a repair of that particular report. A recorded
verification override remains available for a data-only fix a person has reviewed.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_bug_regression_verified import OK, REFUSED, _commit

from ddflow import api
from ddflow.infra import proc as P
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog
from ddflow.services.testrunner.declared import DeclaredRunner, Spec

try:
    from ddflow.api.knowledge import bug_landed as BL
except ImportError:
    # The unfixed tree lacks this module; the regression must still reach its assertion.
    BL = None

TEST = "tests/test_setup_pin.py::test_the_transcript_pin"
DYNAMIC_TEST = "tests/test_setup_pin.py::test_generated"
PARAM_TEST = f"{TEST}[new-case]"
OLD_PARAM_TEST = f"{TEST}[old-case]"
INHERITED_TEST = "tests/test_setup_pin.py::TestChild::test_the_transcript_pin"
CLASS_PARAM_TEST = f"{INHERITED_TEST}[new-case]"
INHERITED_PARAM_TEST = CLASS_PARAM_TEST
HELPER = "def transcript():\n    return {value!r}\n"


def _cli(repo: Path, *args: str) -> None:
    code, out, err = run_cli(repo, *args)
    assert code == OK, (args, out, err)


def _pin_source(kind: str, long_failure: bool = False) -> str:
    expected = {
        "sidecar": "Path(__file__).with_suffix('.txt').read_text()",
        "outside-tests": "(Path(__file__).parents[1] / 'expected_setup_pin.txt').read_text()",
        "literal": "'new transcript\\n'",
    }[kind]
    header = (
        "from pathlib import Path\n\n"
        "from helpers import transcript\n\n\n"
        "def test_the_transcript_pin():\n"
    )
    if long_failure:
        return (
            f"{header}    expected = {expected}\n"
            "    bad = [] if transcript() == expected else [f'origin: {transcript()}']\n"
            "    bad += [f'identical tail {i}' for i in range(50)] if bad else []\n"
            "    if bad:\n"
            "        raise AssertionError('\\n'.join(bad))\n"
        )
    return header + f"    assert transcript() == {expected}\n"


def _param_pin_source(cases: list[str]) -> str:
    return (
        "import pytest\n\nfrom helpers import transcript\n\n\n"
        f"@pytest.mark.parametrize('case', {cases!r})\n"
        "def test_the_transcript_pin(case):\n"
        "    assert transcript() == 'new transcript\\n', case\n\n\n"
        "def test_existing_cover():\n    assert True\n"
    )


def _dynamic_pin_source() -> str:
    return (
        "from pathlib import Path\n\nfrom helpers import transcript\n\n\n"
        "def _pin():\n"
        "    expected = Path(__file__).with_suffix('.txt').read_text()\n"
        "    assert transcript() == expected\n\n\n"
        "globals()['test_' + 'generated'] = _pin\n"
    )


def _inherited_pin_source() -> str:
    return "from shared_checks import SharedChecks\n\n\nclass TestChild(SharedChecks):\n    pass\n"


def _inherited_base_source(*, pin: bool, cover: bool = False, parametrized: bool = False) -> str:
    source = "from pathlib import Path\n\nfrom helpers import transcript\n\n\nclass SharedChecks:\n"
    if cover:
        source += "    def test_existing_cover(self):\n        assert True\n\n"
    if pin:
        arguments = "self, case" if parametrized else "self"
        decorator = (
            "    import pytest\n\n    @pytest.mark.parametrize('case', ['new-case'])\n"
            if parametrized
            else ""
        )
        source += (
            f"{decorator}    def test_the_transcript_pin({arguments}):\n"
            "        expected = (Path(__file__).parent / 'test_setup_pin.txt').read_text()\n"
            "        assert transcript() == expected\n"
        )
    return source


def _class_pin_source(*, parametrized: bool) -> str:
    return _inherited_base_source(pin=True, parametrized=parametrized).replace(
        "SharedChecks", "TestChild"
    )


def _set_expectation(repo: Path, kind: str, value: str, long_failure: bool = False) -> None:
    if kind == "literal":
        (repo / "tests" / "test_setup_pin.py").write_text(
            _pin_source(kind, long_failure).replace("new transcript", value.strip())
        )
        return
    target = repo / "tests" / "test_setup_pin.txt"
    if kind == "outside-tests":
        target = repo / "expected_setup_pin.txt"
    target.write_text(value)


def _assert_green(repo: Path) -> None:
    run = P.capture([sys.executable, "-m", "pytest", "-q", TEST], cwd=repo, timeout=60)
    assert run.returncode == 0, run.stdout + run.stderr


def _write_initial_node(
    tests: Path, kind: str, long_failure: bool, new_node: str, existing: str
) -> None:
    inherited = existing == "inherited" or new_node.startswith("inherited")
    if inherited:
        (tests / "shared_checks.py").write_text(
            _inherited_base_source(
                pin=existing == "inherited" or new_node == "inherited-case",
                cover=new_node == "inherited",
            )
        )
    if existing == "dynamic":
        source = _dynamic_pin_source()
    elif new_node == "class-case":
        source = _class_pin_source(parametrized=False)
    elif new_node == "case-transition":
        source = _pin_source(kind)
    elif inherited:
        source = _inherited_pin_source()
    elif new_node == "case":
        source = _param_pin_source(["old-case"])
    elif new_node:
        source = "def test_existing_cover():\n    assert True\n"
        if new_node == "comment":
            source += "\n# test_the_transcript_pin is planned here\n"
    else:
        source = _pin_source(kind, long_failure)
    (tests / "test_setup_pin.py").write_text(source)


def _introduce_node(tests: Path, kind: str, new_node: str) -> None:
    if not new_node:
        return
    if new_node == "case-transition":
        (tests / "test_setup_pin.py").write_text(_param_pin_source(["new-case"]))
        message = "parametrize the regression node"
    elif new_node == "class-case":
        (tests / "test_setup_pin.py").write_text(_class_pin_source(parametrized=True))
        message = "parametrize the class regression node"
    elif new_node == "inherited":
        (tests / "shared_checks.py").write_text(_inherited_base_source(pin=True, cover=True))
        message = "add the inherited regression node"
    elif new_node == "inherited-case":
        (tests / "shared_checks.py").write_text(_inherited_base_source(pin=True, parametrized=True))
        message = "parametrize the inherited regression node"
    elif new_node == "case":
        (tests / "test_setup_pin.py").write_text(_param_pin_source(["old-case", "new-case"]))
        message = "add the regression case to an existing parametrisation"
    else:
        (tests / "test_setup_pin.py").write_text(_pin_source(kind))
        message = "add the regression node to an existing module"
    _commit(tests.parent, message)


def _history(
    repo: Path,
    *,
    re_record: bool,
    kind: str = "sidecar",
    traceback: bool = True,
    long_failure: bool = False,
    new_node: str = "",
    xdist: bool = False,
    filtered: str = "",
    usage_error: bool = False,
    existing: str = "",
) -> str:
    """Build a real repair, then optionally make the same pin stale and re-record it."""
    _cli(repo, "init")
    options = "-q -n 2" if xdist else "-q"
    if filtered:
        options += f" {filtered}"
    if usage_error:
        options += " --definitely-not-a-pytest-option"
    if not traceback:
        options += " --tb=no"
    _cli(
        repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest {options}"
    )
    tests = repo / "tests"
    tests.mkdir()
    _write_initial_node(tests, kind, long_failure, new_node, existing)
    _set_expectation(repo, kind, "new transcript\n", long_failure)
    (tests / "helpers.py").write_text(HELPER.format(value="old transcript\n"))
    _commit(repo, "the original failing transcript pin")
    _cli(repo, "bug", "found", "--id", "B1", "--summary", "the transcript behaviour is wrong")

    _introduce_node(tests, kind, new_node)
    (tests / "helpers.py").write_text(HELPER.format(value="new transcript\n"))
    _commit(repo, "repair the transcript behaviour")
    repair = W.rev(repo, "HEAD")
    if long_failure:
        _assert_green(repo)
    if not re_record:
        return repair

    _set_expectation(repo, kind, "old transcript\n", long_failure)
    _commit(repo, "an independent change makes the pin stale again")
    _set_expectation(repo, kind, "new transcript\n", long_failure)
    _commit(repo, "re-record the transcript expectation")
    if long_failure:
        _assert_green(repo)
    return W.rev(repo, "HEAD")


def test_a_test_helper_repair_is_an_eligible_landing(repo):
    """Tests can import executable helpers not named like pytest modules."""
    repair = _history(repo, re_record=False)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


def test_a_new_node_in_an_existing_module_keeps_the_ordinary_landing_check(repo):
    repair = _history(repo, re_record=False, new_node="function")

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


def test_xdist_a_new_node_in_an_existing_module_keeps_the_ordinary_landing_check(repo):
    repair = _history(repo, re_record=False, new_node="function", xdist=True)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


@pytest.mark.parametrize("xdist", [False, True], ids=["pytest", "xdist"])
def test_a_comment_only_mention_keeps_the_ordinary_landing_check(repo, xdist):
    repair = _history(repo, re_record=False, new_node="comment", xdist=xdist)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


def test_xdist_a_new_parametrised_case_keeps_the_ordinary_landing_check(repo):
    repair = _history(repo, re_record=False, new_node="case", xdist=True)

    out = api.bug_fixed(repo, "B1", regression_test=PARAM_TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


def test_xdist_a_new_case_of_a_formerly_plain_node_keeps_the_ordinary_landing_check(repo):
    repair = _history(repo, re_record=False, new_node="case-transition", xdist=True)

    out = api.bug_fixed(repo, "B1", regression_test=PARAM_TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


def test_xdist_a_new_case_of_a_class_node_keeps_the_ordinary_landing_check(repo):
    repair = _history(repo, re_record=False, new_node="class-case", xdist=True)

    out = api.bug_fixed(repo, "B1", regression_test=CLASS_PARAM_TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


def test_xdist_a_new_inherited_node_keeps_the_ordinary_landing_check(repo):
    repair = _history(repo, re_record=False, new_node="inherited", xdist=True)

    out = api.bug_fixed(repo, "B1", regression_test=INHERITED_TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


def test_xdist_a_new_case_of_an_inherited_node_keeps_the_ordinary_landing_check(repo):
    repair = _history(repo, re_record=False, new_node="inherited-case", xdist=True)

    out = api.bug_fixed(repo, "B1", regression_test=INHERITED_PARAM_TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


def test_a_declared_parent_only_listing_does_not_prove_child_absence(repo, monkeypatch):
    child = "tests/test_a.py::TestChild::test_pin"
    reader = DeclaredRunner(Spec("custom", match=r"^run-tests$", collect="{command} --list {ids}"))

    def parent_listing(_gate, _tree, **kwargs):
        kwargs["keep_output"]("tests/test_a.py::TestChild\n")
        return "passed", {}

    monkeypatch.setattr(BL.G, "run_command_gate", parent_listing)

    assert not BL._listing_proves_absent(repo, None, "run-tests", repo, child, reader)


def test_collection_uses_the_isolated_regression_gate(repo, monkeypatch):
    gate_ids = []

    def collected(gate, _tree, **kwargs):
        gate_ids.append(gate.id)
        kwargs["keep_output"](f"{TEST}\n")
        return "passed", {}

    monkeypatch.setattr(BL.G, "run_command_gate", collected)

    assert not BL._listing_proves_absent(repo, None, "pytest", repo, TEST, BL.TR.PYTEST)
    assert gate_ids == ["regression_check"]


def test_xdist_a_filtered_existing_node_is_not_a_missing_test(repo):
    repair = _history(repo, re_record=False, xdist=True, filtered="-k does_not_match")

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)

    assert out.exit == REFUSED, out
    assert "different failure" in out.reason, out.reason


def test_a_dynamic_existing_node_is_not_a_missing_test(repo, monkeypatch):
    compared = []

    def different_failure(candidate, reported):
        compared.append((candidate, reported))
        return False

    monkeypatch.setattr(BL, "_same_failure", different_failure)
    repair = _history(repo, re_record=False, existing="dynamic")

    out = api.bug_fixed(repo, "B1", regression_test=DYNAMIC_TEST, landed=repair)

    assert out.exit == REFUSED, out
    assert compared, "a dynamically defined existing test was not compared"


def test_a_filtered_existing_parametrized_case_is_not_a_missing_test(repo):
    repair = _history(repo, re_record=False, new_node="case", xdist=True)
    _cli(
        repo,
        "config",
        "--set",
        "gate.unit_tests.command",
        f"{sys.executable} -m pytest -q -n 2 -k test_existing_cover",
    )

    out = api.bug_fixed(repo, "B1", regression_test=OLD_PARAM_TEST, landed=repair)

    assert out.exit == REFUSED, out
    assert "different failure" in out.reason, out.reason
    assert not [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]


def test_an_inherited_existing_node_is_not_a_missing_test(repo, monkeypatch):
    compared = []

    def different_failure(candidate, reported):
        compared.append((candidate, reported))
        return False

    monkeypatch.setattr(BL, "_same_failure", different_failure)
    re_record = _history(repo, re_record=True, existing="inherited")

    out = api.bug_fixed(repo, "B1", regression_test=INHERITED_TEST, landed=re_record)

    assert out.exit == REFUSED, out
    assert "different failure" in out.reason, out.reason
    assert compared, "the inherited node's reported and pre-landing failures were not compared"
    assert not [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]


def test_an_existing_node_with_a_pytest_usage_error_is_not_a_missing_test(repo):
    repair = _history(repo, re_record=False, usage_error=True)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)

    assert out.exit == REFUSED, out
    assert "different failure" in out.reason, out.reason


def test_a_long_matching_failure_still_allows_the_actual_repair(repo):
    repair = _history(repo, re_record=False, kind="literal", long_failure=True)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


def test_suppressed_assertion_text_does_not_disable_attribution(repo):
    """A current --tb=no preference cannot turn a captured old failure into a new test."""
    re_record = _history(repo, re_record=True, traceback=False)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=re_record)

    assert out.exit == REFUSED, out
    assert "different failure" in out.reason, out.reason
    assert not [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]


def test_mutation_does_not_excuse_a_different_landed_failure(repo):
    re_record = _history(repo, re_record=True)
    mutation = {
        "file": "tests/helpers.py",
        "old": "return 'new transcript\\n'",
        "new": "return 'old transcript\\n'",
    }

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=re_record, mutation=mutation)

    assert out.exit == REFUSED, out
    assert "different failure" in out.reason, out.reason
    assert not [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]


def test_a_bounded_output_tail_cannot_hide_a_failure_difference(repo):
    re_record = _history(repo, re_record=True, kind="literal", long_failure=True)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=re_record)

    assert out.exit == REFUSED, out
    assert "different failure" in out.reason, out.reason
    assert not [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]


def test_an_unavailable_report_commit_cannot_be_read_as_a_new_test(repo, monkeypatch):
    re_record = _history(repo, re_record=True)
    missing = {"tree": {"tree_sha": "0" * 40}}
    monkeypatch.setattr(BL.RB, "read", lambda _repo, _link: missing)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=re_record)

    assert out.exit == REFUSED, out
    assert "reported failure" in out.reason, out.reason
    assert not [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]


def test_a_present_but_nonfailing_original_is_not_a_missing_test(tmp_path, monkeypatch):
    monkeypatch.setattr(BL, "_reported_sha", lambda _repo, _bug: "a" * 40)
    monkeypatch.setattr(BL, "_assertion_at", lambda *_args: BL._Observation())

    why = BL._failure_attribution_why(tmp_path, None, object(), ("b" * 40, "a" * 40), [TEST])

    assert "cannot be checked" in why, why
    assert "--skip-regression-verify" in why, why


@pytest.mark.parametrize("kind", ["sidecar", "outside-tests", "literal"])
def test_a_later_re_record_of_a_different_failure_is_refused(repo, kind):
    re_record = _history(repo, re_record=True, kind=kind)

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=re_record)

    assert out.exit == REFUSED, out
    assert "different failure" in out.reason, out.reason
    assert "--skip-regression-verify" in out.reason, out.reason
    assert not [e for e in EventLog(repo).read_all() if e.kind == "bug.fixed"]
    if kind == "sidecar":
        reviewed = api.bug_fixed(
            repo,
            "B1",
            regression_test=TEST,
            landed=re_record,
            verify_regression=False,
            verify_reason="a person reviewed the data-only re-record",
        )
        assert reviewed.exit == OK, reviewed.reason
        assert reviewed.data["regression_verified"] == "overridden", reviewed.data
