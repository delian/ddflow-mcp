"""D-promiscuous-tolerate-main-red-2026-12-02 (Bc084e96b8d): a failing named test in the
standalone proof does not hold a merge when it is red on the target with the same failure text
and is neither one of the change's own tests nor an import-reach covering test. An always-run
guard and a weak-rank pick are named tests, but they do not cover the change by reach."""

from __future__ import annotations

from pathlib import Path

from conftest import run_cli
from test_main_red_standalone import (
    CALC_OK,
    FILES,
    PYTEST,
    _commit_files,
    _merge,
    _project,
    _record,
)

from ddflow.services import baseline_store as BS
from ddflow.services import red_proof as RP

GUARD_ID = "tests/test_guard.py::test_guard"
GUARD = "ALWAYS = True\n\n\ndef test_guard():\n    assert 0, 'the repo-wide scan is red'\n"
OTHER = "ALWAYS = True\n\n\ndef test_guard():\n    assert 0, 'a different red'\n"


def _red_guard(repo: Path, text: str = GUARD, digest: str = "") -> None:
    """A project whose always-run guard is red on the target, the record naming it."""
    _project(repo, {"tests/test_guard.py": text})
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    _record(repo, head, {"tests/test_red.py::test_red": "", GUARD_ID: digest})


def test_an_always_run_guard_red_on_the_target_does_not_hold_a_covered_change(repo: Path) -> None:
    _red_guard(repo)
    code, said = _merge(repo, "T1", CALC_OK)
    assert code == 0, said
    assert "tolerated" in said and GUARD_ID in said


def test_the_tolerated_guard_is_recorded_in_the_proof(repo: Path) -> None:
    _red_guard(repo)
    from ddflow import api

    run_cli(repo, "task", "add", "T2", "--title", "t", "--globs", "pkg/calc.py")
    run_cli(repo, "claim", "T2")
    tree = repo / ".ddflow" / "worktrees" / "T2"
    _commit_files(tree, CALC_OK, "T2: change")
    from helpers import state as _state

    holder = _state(repo).items["T2"].lease.holder
    result = api.merge_item(repo, "T2", agent=holder)
    assert result.exit == 0, getattr(result, "reason", "")
    proof = result.data["red_proof"]
    assert proof["result"] == "passed"
    assert GUARD_ID in proof["tolerated"]


def test_a_guard_that_is_not_red_on_the_target_still_holds(repo: Path) -> None:
    _project(repo, {"tests/test_guard.py": GUARD})  # the record does not name it
    code, said = _merge(repo, "T1", CALC_OK)
    assert code == 3, said
    assert GUARD_ID in said


def test_a_guard_red_on_the_target_with_another_failure_holds(repo: Path) -> None:
    text = BS.digest_of("a different red")
    _red_guard(repo, GUARD, digest=BS.digest_of("not what the guard says now"))
    del text
    code, said = _merge(repo, "T1", CALC_OK)
    assert code == 3, said
    assert GUARD_ID in said


def test_a_test_of_the_change_red_on_the_target_still_holds(repo: Path) -> None:
    broken = {"tests/test_calc.py": "def test_double():\n    assert 0\n"}
    _project(repo, broken)
    head = _commit_files(repo, {"base2.md": "more\n"}, "the red moves")
    _record(repo, head, {"tests/test_calc.py::test_double": ""})
    code, said = _merge(repo, "T1", {**CALC_OK, **broken})
    assert code == 3, said
    assert "tests/test_calc.py::test_double" in said


def test_an_import_reach_test_red_on_the_target_still_holds(repo: Path) -> None:
    _project(
        repo, {"tests/test_red.py": "from pkg import shared\n\n\ndef test_red():\n    assert 0\n"}
    )
    code, said = _merge(repo, "T1", {"pkg/shared.py": "VALUE = 2\n"})
    assert code == 3, said
    assert "already red" in said


def _ev(reasons: dict[str, str]) -> dict:
    return {"failed_reasons": reasons}


def test_the_same_failure_text_is_judged_by_digest() -> None:
    red = {"a::t"}
    same = {"a::t": BS.digest_of("boom")}
    tolerated, held = RP._tolerated(("a::t",), _ev({"a::t": "boom"}), red, same, set())
    assert (tolerated, held) == (("a::t",), ())
    other = {"a::t": BS.digest_of("another")}
    tolerated, held = RP._tolerated(("a::t",), _ev({"a::t": "boom"}), red, other, set())
    assert (tolerated, held) == ((), ("a::t",))


def test_a_record_with_no_text_compares_nothing_and_does_not_hold() -> None:
    tolerated, held = RP._tolerated(("a::t",), _ev({"a::t": "boom"}), {"a::t"}, {"a::t": ""}, set())
    assert (tolerated, held) == (("a::t",), ())


def test_a_file_the_change_reaches_is_never_tolerated() -> None:
    tolerated, held = RP._tolerated(
        ("a.py::t",), _ev({"a.py::t": "boom"}), {"a.py::t"}, {"a.py::t": ""}, {"a.py"}
    )
    assert (tolerated, held) == ((), ("a.py::t",))


def test_an_id_that_is_not_red_on_the_target_is_held() -> None:
    tolerated, held = RP._tolerated(("a::new",), _ev({}), {"a::t"}, {}, set())
    assert (tolerated, held) == ((), ("a::new",))


def test_the_pytest_command_constant_is_the_one_the_project_tests_use() -> None:
    assert "pytest" in PYTEST and FILES["pytest.ini"]
