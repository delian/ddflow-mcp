"""`bug fixed --landed <sha>` with a regression test that landed after the fix (Bebd0a49eab).

The check ran the test on the landing, where its file did not exist yet, and refused a proof that was
there to be had. The test files now come from the head of the base and are placed on the landing AND on
its first parent: the same files on both, so the fix is all that differs between the two runs.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_bug_regression_verified import (
    FAILS_FIRST,
    OK,
    REFUSED,
    _case,
    _commit,
    _fixed_events,
    _merge,
)

from ddflow import api
from ddflow.infra import worktree as W
from ddflow.services.gates import support_files

TEST = "tests/test_f.py::test_f"
#: The same test, reaching the code through a helper module of the tests.
THROUGH_A_HELPER = (
    "import pathlib, sys\n"
    "sys.path.insert(0, str(pathlib.Path(__file__).parent))\n"
    "from _calls import call_f\n\n\n"
    "def test_f():\n"
    "    assert call_f() == 2\n"
)
HELPER = (
    "import pathlib, sys\n"
    "sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))\n"
    "from src import f as call_f\n"
)


def _fix_then(repo: Path, later: dict[str, str], *, first: dict[str, str] | None = None) -> str:
    """Bug B1; a commit that repairs `src.f`; then a later commit that writes ``later``. ``first``: test
    files that were there from the start. Returns the repair."""
    code, out, err = run_cli(repo, "init")
    assert code == OK, out + err
    run_cli(repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest -q")
    (repo / "src.py").write_text("def f():\n    return 1\n")
    _write(repo, first or {})
    _commit(repo, "f, unrepaired")
    run_cli(repo, "bug", "found", "--id", "B1", "--summary", "f returns 1")
    (repo / "src.py").write_text("def f():\n    return 2\n")
    _commit(repo, "repair f")
    repair = W.rev(repo, "HEAD")
    _write(repo, later)
    _commit(repo, "the regression test, later")
    return repair


def _write(repo: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)


def test_a_test_that_landed_after_the_fix_proves_it(repo):
    repair = _fix_then(repo, {"tests/test_f.py": FAILS_FIRST})
    head = W.rev(repo, "HEAD")

    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)

    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data
    (data,) = _fixed_events(repo)
    proof = data["regression_verify"]
    assert (proof["prefix_outcome"], proof["fix_outcome"]) == ("failed", "passed")
    assert (proof["tree"], proof["tests_from"]) == (repair, head), (
        "the record says where it came from"
    )
    assert proof["tests_placed"] == ["tests/test_f.py"]


def test_a_new_test_in_a_module_the_landing_already_had_proves_it(repo):
    older = "def test_other():\n    assert True\n"
    repair = _fix_then(
        repo, {"tests/test_f.py": older + "\n\n" + FAILS_FIRST}, first={"tests/test_f.py": older}
    )
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


def test_a_helper_the_later_test_needs_is_placed_with_it(repo):
    repair = _fix_then(repo, {"tests/test_f.py": THROUGH_A_HELPER, "tests/_calls.py": HELPER})
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == OK, out.reason
    placed = out.data["regression_verify"]["tests_placed"]
    assert placed == ["tests/_calls.py", "tests/test_f.py"]


def test_a_helper_package_and_the_package_around_the_test_are_placed_too(repo):
    """Relative and dotted imports: `tests` is a package here, and so is the helper (roborev 7973)."""
    later = {
        "tests/__init__.py": "",
        "tests/calls/__init__.py": "from .deep import call_f\n",
        "tests/calls/deep.py": HELPER.replace("parents[1]", "parents[2]"),
        "tests/test_f.py": "from .calls import call_f\n\n\ndef test_f():\n    assert call_f() == 2\n",
    }
    repair = _fix_then(repo, later)
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == OK, out.reason
    assert out.data["regression_verify"]["tests_placed"] == sorted(later)


def test_a_dotted_import_of_a_package_beside_the_test_is_placed_too(repo):
    """`tests` is no package here, so pytest puts it on the path itself (roborev 7975)."""
    later = {
        "tests/calls/__init__.py": "",
        "tests/calls/deep.py": HELPER.replace("parents[1]", "parents[2]"),
        "tests/test_f.py": "import calls.deep\n\n\ndef test_f():\n    assert calls.deep.call_f() == 2\n",
    }
    repair = _fix_then(repo, later)
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == OK, out.reason
    assert out.data["regression_verify"]["tests_placed"] == sorted(later)


def test_every_helper_a_test_in_a_package_may_mean_is_placed(tmp_path):
    """pytest starts above the package, Python 3's importlib mode does not: both files count."""
    _write(tmp_path, {"tests/pkg/__init__.py": "", "tests/pkg/test_f.py": "import helpers\n"})
    _write(tmp_path, {"tests/pkg/helpers.py": "x = 1\n", "tests/helpers.py": "x = 2\n"})
    placed = support_files(tmp_path, ["tests/pkg/test_f.py"], lambda rel: rel.startswith("tests/"))
    assert placed == [
        "tests/helpers.py",
        "tests/pkg/__init__.py",
        "tests/pkg/helpers.py",
        "tests/pkg/test_f.py",
    ]


def test_the_projects_own_code_is_never_placed(tmp_path):
    """A test that imports the product: a later product file on both trees would be a later repair."""
    _write(tmp_path, {"src.py": "x = 1\n", "pkg/__init__.py": "", "tests/_h.py": "import src\n"})
    _write(tmp_path, {"tests/test_f.py": "import _h, pkg, src\n", "conftest.py": ""})
    placed = support_files(
        tmp_path, ["tests/test_f.py"], lambda rel: rel.startswith("tests/") or rel == "conftest.py"
    )
    assert placed == ["conftest.py", "tests/_h.py", "tests/test_f.py"]


def test_a_test_its_own_conftest_skips_guards_nothing(repo):
    """Alone it fails before the fix and passes after; in the suite it never runs (roborev 7968)."""
    conftest = (
        "import pytest\n\n\ndef pytest_collection_modifyitems(items):\n"
        "    for item in items:\n        item.add_marker(pytest.mark.skip('off'))\n"
    )
    repair = _fix_then(repo, {"tests/test_f.py": FAILS_FIRST, "tests/conftest.py": conftest})
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == REFUSED, out.data
    assert not _fixed_events(repo)


def test_a_helper_that_needs_newer_code_does_not_hide_the_proof(repo):
    """The later conftest cannot load on the old commits: the named file alone then settles it."""
    later = {
        "tests/test_f.py": FAILS_FIRST,
        "tests/conftest.py": "import pathlib, sys\n"
        "sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))\n"
        "import newer  # noqa: F401\n",
        "newer.py": "x = 1\n",
    }
    repair = _fix_then(repo, later)
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == OK, out.reason
    assert out.data["regression_verify"]["tests_placed"] == ["tests/test_f.py"]


def test_a_hook_that_breaks_the_collection_does_not_hide_the_proof(repo):
    """Loaded, but failing while pytest collects (exit 2 or 3, not 4 or 5; roborev 7971)."""
    later = {
        "tests/test_f.py": FAILS_FIRST,
        "tests/conftest.py": "import pathlib, sys\n"
        "sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))\n\n\n"
        "def pytest_collection_modifyitems(items):\n    import newer  # noqa: F401\n",
        "newer.py": "x = 1\n",
    }
    repair = _fix_then(repo, later)
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == OK, out.reason
    assert out.data["regression_verify"]["tests_placed"] == ["tests/test_f.py"]


def test_a_skip_its_own_files_decide_on_the_landing_is_not_taken_away(repo):
    """It passes on the head and is skipped on the landing: alone it would pass there too."""
    later = {
        "tests/test_f.py": FAILS_FIRST,
        "tests/conftest.py": "import pathlib\n\nimport pytest\n\n\n"
        "def pytest_collection_modifyitems(items):\n"
        "    if not (pathlib.Path(__file__).resolve().parents[1] / 'newer.py').exists():\n"
        "        for item in items:\n            item.add_marker(pytest.mark.skip('old code'))\n",
        "newer.py": "x = 1\n",
    }
    repair = _fix_then(repo, later)
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == REFUSED, out.data
    assert "skipped" in out.reason, out.reason


def test_a_new_case_of_an_old_test_is_a_later_test(repo):
    """The landing defines `test_f`, but not this case of it (roborev 7968)."""
    head, body = FAILS_FIRST.split("def test_f():\n")
    old = "import pytest\n" + head
    old += "@pytest.mark.parametrize('case', [0])\ndef test_f(case):\n    assert case == 0\n"
    new = old.replace("[0]", "[0, 2]").replace("assert case == 0", "assert case in (0, f())")
    repair = _fix_then(repo, {"tests/test_f.py": new}, first={"tests/test_f.py": old})
    del body
    out = api.bug_fixed(repo, "B1", regression_test=f"{TEST}[2]", landed=repair)
    assert out.exit == OK, out.reason
    assert out.data["regression_verify"]["tests_from"], out.data


def test_the_wrong_landing_is_refused_with_a_later_test_too(repo):
    """The named commit did not repair it: the test passes before it as well."""
    _fix_then(repo, {"tests/test_f.py": FAILS_FIRST})
    (repo / "other.py").write_text("x = 1\n")
    _commit(repo, "an unrelated change")
    unrelated = W.rev(repo, "HEAD")
    _write(repo, {"tests/test_g.py": FAILS_FIRST.replace("test_f", "test_g")})
    _commit(repo, "one more test")
    out = api.bug_fixed(repo, "B1", regression_test="tests/test_g.py::test_g", landed=unrelated)
    assert out.exit == REFUSED, out
    assert "PASSES on the pre-fix tree" in out.reason, out.reason
    assert not _fixed_events(repo)


def test_a_test_that_only_passes_with_later_code_is_refused(repo):
    """The fix commit alone does not make it pass: it is not proof of that commit."""
    repair = _fix_then(repo, {"tests/test_f.py": FAILS_FIRST.replace("== 2", "== 3")})
    (repo / "src.py").write_text("def f():\n    return 3\n")
    _commit(repo, "a second repair")
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == REFUSED, out
    assert "does not pass on the fixed tree" in out.reason, out.reason
    assert not _fixed_events(repo)


def test_a_test_that_fails_on_the_head_of_the_base_is_refused(repo):
    repair = _fix_then(repo, {"tests/test_f.py": FAILS_FIRST})
    (repo / "src.py").write_text("def f():\n    return 1\n")
    _commit(repo, "break it again")
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == REFUSED, out
    assert "where it comes from" in out.reason, out.reason
    assert not _fixed_events(repo)


@pytest.mark.parametrize(
    "later",
    [
        "def test_other():\n    assert True\n",  # the module came, the named test did not
        "import pytest\n\npytest.skip('not here', allow_module_level=True)\n\n\ndef test_f():\n    pass\n",
        "import no_such_module\n\n\ndef test_f():\n    pass\n",
    ],
    ids=["absent", "skipped", "import-error"],
)
def test_a_run_with_no_test_in_it_is_never_a_proof(repo, later):
    repair = _fix_then(repo, {"tests/test_f.py": later})
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit != OK, out.data
    assert not _fixed_events(repo)


def test_a_test_the_parent_cannot_even_import_is_not_a_failure_before_the_fix(repo):
    """An import error on the parent is a test that never ran, not one that failed."""
    names_new_code = "from src import f, added\n\n\ndef test_f():\n    assert added() == f() == 2\n"
    _fix_then(repo, {"notes.txt": "x"})
    (repo / "src.py").write_text("def f():\n    return 2\n\n\ndef added():\n    return 2\n")
    _commit(repo, "add a function")
    landed = W.rev(repo, "HEAD")
    source = "import pathlib, sys\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))\n"
    _write(repo, {"tests/test_f.py": source + names_new_code})
    _commit(repo, "its test, later")
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=landed)
    assert out.exit == REFUSED, out
    assert not _fixed_events(repo)


def test_a_test_the_landing_holds_still_comes_from_the_landing(repo):
    """The ordinary case is untouched: a later edit of the test does not reach the check."""
    code, out, err = run_cli(repo, "init")
    assert code == OK, out + err
    run_cli(repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest -q")
    (repo / "src.py").write_text("def f():\n    return 1\n")
    _commit(repo, "f, unrepaired")
    run_cli(repo, "bug", "found", "--id", "B1", "--summary", "f returns 1")
    _write(repo, {"src.py": "def f():\n    return 2\n", "tests/test_f.py": FAILS_FIRST})
    _commit(repo, "repair f, with its test")
    repair = W.rev(repo, "HEAD")
    _write(repo, {"tests/test_f.py": "def test_f():\n    assert True\n"})
    _commit(repo, "weaken the test")
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == OK, out.reason
    assert "tests_from" not in out.data["regression_verify"]


def test_each_test_comes_from_where_it_landed(repo):
    """One came with the fix and was changed later to need newer code; one came later (roborev 7979)."""
    code, out, err = run_cli(repo, "init")
    assert code == OK, out + err
    run_cli(repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest -q")
    _write(repo, {"src.py": "def f():\n    return 1\n"})
    _commit(repo, "f, unrepaired")
    run_cli(repo, "bug", "found", "--id", "B1", "--summary", "f returns 1")
    _write(repo, {"src.py": "def f():\n    return 2\n", "tests/test_f.py": FAILS_FIRST})
    _commit(repo, "repair f, with its test")
    repair = W.rev(repo, "HEAD")
    needs_more = FAILS_FIRST.replace("import f\n", "import f, g\n").replace("== 2", "== g() == 2")
    _write(repo, {"src.py": "def f():\n    return 2\n\n\ndef g():\n    return 2\n"})
    _write(repo, {"tests/test_f.py": needs_more})
    _write(repo, {"tests/test_h.py": FAILS_FIRST.replace("test_f", "test_h")})
    _commit(repo, "more code, and one more test")
    named = [TEST, "tests/test_h.py::test_h"]

    out = api.bug_fixed(repo, "B1", regression_test=named, landed=repair)

    assert out.exit == OK, out.reason
    proof = out.data["regression_verify"]
    assert "tests_from" not in proof and proof["later_tests"]["tests_placed"] == ["tests/test_h.py"]


def test_one_later_test_that_fails_refuses_the_close(repo):
    never = "def test_n():\n    assert False\n"
    repair = _fix_then(repo, {"tests/test_f.py": FAILS_FIRST, "tests/test_n.py": never})
    named = [TEST, "tests/test_n.py::test_n"]
    out = api.bug_fixed(repo, "B1", regression_test=named, landed=repair)
    assert out.exit == REFUSED, out.data
    assert not _fixed_events(repo)


def test_breaking_the_later_test_is_no_proof_of_a_fix_in_the_test_files(repo):
    """The fix changed a test helper; the mutation breaks the later test instead (roborev 7977)."""
    code, out, err = run_cli(repo, "init")
    assert code == OK, out + err
    run_cli(repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest -q")
    _write(repo, {"src.py": "def f():\n    return 2\n", "tests/_slow.py": "TRIES = 9\n"})
    _commit(repo, "a slow helper")
    run_cli(repo, "bug", "found", "--id", "B1", "--summary", "the helper is slow")
    _write(repo, {"tests/_slow.py": "TRIES = 1\n"})
    _commit(repo, "a fast helper")
    repair = W.rev(repo, "HEAD")
    _write(repo, {"tests/test_f.py": FAILS_FIRST})
    _commit(repo, "a test, later")
    mutation = {"file": "tests/test_f.py", "old": "f() == 2", "new": "f() == 3"}
    for given in (mutation, None):
        out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair, mutation=given)
        assert out.exit == REFUSED, out.data
    assert not _fixed_events(repo)


def test_without_a_named_landing_a_test_the_fix_does_not_hold_is_still_refused(repo):
    """On that route a check that could not run closes the bug with the gap on record, so a later test,
    which may well not run on the old commits, must not reach it."""
    wt = _case(repo)
    (wt / "tests" / "test_f.py").unlink()
    (wt / "tests" / "test_other.py").write_text("def test_other():\n    assert True\n")
    _commit(wt, "the fix without its test")
    _merge(repo)
    _write(repo, {"tests/test_f.py": "import no_such_module\n\n\ndef test_f():\n    pass\n"})
    _commit(repo, "a test that cannot run")
    out = api.bug_fixed(repo, "B1", regression_test=TEST)
    assert out.exit == REFUSED, out.data
    assert not _fixed_events(repo)


# --- B-landed-new-test-in-empty-module -----------------------------------------------------------


@pytest.mark.parametrize("workers", ["", " -n 2"], ids=["pytest", "xdist"])
def test_a_module_without_tests_at_the_report_does_not_hold_the_test(repo, workers):
    """When the bug was filed the module existed and held no test: collecting it exits 5, which was
    read as "cannot tell" and refused the new test as a different failure."""
    code, out, err = run_cli(repo, "init")
    assert code == OK, out + err
    run_cli(
        repo,
        "config",
        "--set",
        "gate.unit_tests.command",
        f"{sys.executable} -m pytest -q{workers}",
    )
    _write(repo, {"src.py": "def f():\n    return 1\n", "tests/test_f.py": '"""Tests of f."""\n'})
    _commit(repo, "f, unrepaired, and a test module with no test")
    run_cli(repo, "bug", "found", "--id", "B1", "--summary", "f returns 1")
    _write(repo, {"src.py": "def f():\n    return 2\n", "tests/test_f.py": FAILS_FIRST})
    _commit(repo, "repair f, with its test")
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=W.rev(repo, "HEAD"))
    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data


@pytest.mark.parametrize("held", ["defined", "inherited"])
def test_a_module_that_was_skipped_whole_may_have_held_the_test(repo, held):
    """It exits 5 too, and it does hold the test: that is not proof of a new one."""
    skipped = "import pytest\n\npytest.skip('off', allow_module_level=True)\n\n\n"
    skipped += FAILS_FIRST if held == "defined" else "from shared import *\n"
    code, out, err = run_cli(repo, "init")
    assert code == OK, out + err
    run_cli(repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest -q")
    _write(repo, {"src.py": "def f():\n    return 1\n", "tests/test_f.py": skipped})
    _commit(repo, "f, unrepaired, its test skipped")
    run_cli(repo, "bug", "found", "--id", "B1", "--summary", "f returns 1")
    _write(repo, {"src.py": "def f():\n    return 2\n", "tests/test_f.py": FAILS_FIRST})
    _commit(repo, "repair f")
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=W.rev(repo, "HEAD"))
    assert out.exit == REFUSED, out
    assert not _fixed_events(repo)
