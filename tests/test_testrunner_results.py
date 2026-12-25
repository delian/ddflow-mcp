"""Which named tests a finished run saw pass, per runner (Bab89950626): a skipped, deselected or
never collected test is no pass, and a runner that prints no per-test pass says so."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys

import pytest

from ddflow.adapters.fakes.test_runner import FakeTestRunner
from ddflow.services.testrunner import declared as DEC
from ddflow.services.testrunner.pytest_runner import PytestRunner

SUITE = """
import pytest
def test_ok(): pass
@pytest.mark.parametrize("v", ["a::b", "x<y>"])
def test_par(v): pass
def test_skip(): pytest.skip("not here")
class TestK:
    def test_in(self): pass
"""


@pytest.fixture
def ran(tmp_path):
    """A real pytest run that wrote the report the runner asked for."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", "utf-8")  # its own root (B8450be620a)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "test_a.py").write_text(SUITE, "utf-8")
    (tmp_path / "sub" / "test_b.py").write_text(
        "def test_bad(): assert 0\ndef test_good(): pass\n", "utf-8"
    )
    (tmp_path / "sub" / "test_c.py").write_text("def test_one(): pass\n", "utf-8")
    runner = PytestRunner()
    report = tmp_path / "out dir" / "r.xml"
    env = runner.report_env({"PYTEST_ADDOPTS": "-p no:cacheprovider"}, report)
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "sub"],
        cwd=tmp_path,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )
    return runner, done.stdout, report.read_text("utf-8")


def test_pytest_names_what_passed(ran):
    runner, out, report = ran
    good = [
        "sub/test_a.py::test_ok",
        "sub/test_a.py::test_par[a::b]",
        "sub/test_a.py::test_par[x<y>]",
        "sub/test_a.py::TestK::test_in",
        "sub/test_c.py",
    ]
    assert runner.unpassed(out, report, good) == {}
    skipped, gone, unknown = "sub/test_a.py::test_skip", "sub/test_a.py::test_no", "sub/test_d.py"
    whole = "sub/test_a.py"  # one of its tests was skipped, and it may be the one that failed
    assert runner.unpassed(out, report, [skipped, gone, unknown, whole]) == {
        whole: "skipped",
        skipped: "skipped",
        gone: "not run",
        unknown: "not run",
    }


def test_a_file_with_a_failure_is_not_a_passing_file(ran):
    runner, out, report = ran
    named = "sub/test_b.py::test_good"
    assert runner.unpassed(out, report, [named]) == {named: "failed"}


def test_without_the_report_pytest_vouches_for_nothing(ran):
    runner, out, _report = ran
    named = "sub/test_a.py::test_ok"
    assert runner.unpassed(out, "", [named]) == {named: "no per-test results"}


def test_pytest_keeps_the_options_it_was_given(tmp_path):
    env = PytestRunner().report_env({"PYTEST_ADDOPTS": "--maxfail=0"}, tmp_path / "a b.xml")
    words = shlex.split(env["PYTEST_ADDOPTS"])
    assert words == ["--maxfail=0", f"--junitxml={tmp_path / 'a b.xml'}"]


CASES = {
    "tap": "ok 1 - a\nok 2 - s # SKIP x\nnot ok 3 - f\nok 4 - t # TODO\n",
    "go": "--- PASS: a (0.00s)\n--- SKIP: s (0.00s)\n--- FAIL: f (0.00s)\n",
    "cargo": "test a ... ok\ntest s ... ignored\ntest f ... FAILED\n",
    "ctest": "1/3 Test #1: a ........   Passed    0.01 sec\n"
    "2/3 Test #2: s ........***Skipped   0.01 sec\n"
    "The following tests FAILED:\n\t  3 - f (Failed)\n",
    "junit-xml": '<testcase name="a"/><testcase name="s"><skipped/></testcase>'
    '<testcase name="f"><failure message="x"/></testcase>',
}


def _declared(fmt: str) -> DEC.DeclaredRunner:
    return DEC.DeclaredRunner(DEC.Spec(name="custom", match="x", result_format=fmt))


@pytest.mark.parametrize("fmt", sorted(CASES))
def test_a_declared_runner_reads_its_own_format(fmt):
    got = _declared(fmt).unpassed(CASES[fmt], "", ["a", "s", "f", "gone"])
    assert "a" not in got and got["f"] == "failed" and got["gone"] == "not run"
    assert got["s"] in ("skipped", "not run")


def test_go_json_records_are_read_too():
    text = '{"Action":"pass","Package":"p","Test":"a"}\n{"Action":"skip","Package":"p","Test":"s"}'
    assert list(_declared("go").unpassed(text, "", ["a", "s"])) == ["s"]


def test_junit_attributes_say_a_test_did_not_run():
    text = "".join(
        f'<testcase name="{name}" {said}/>'
        for name, said in [
            ("a", 'status="run"'),
            ("b", 'status="notrun"'),
            ("c", 'status="run" result="skipped"'),
            ("d", 'status="fail"'),
        ]
    )
    assert list(_declared("junit-xml").unpassed(text, "", ["a", "b", "c", "d"])) == ["b", "c", "d"]


def test_nextest_counters_are_not_part_of_the_id():
    text = "    PASS [   0.004s] (1/2) crate a\n    FAIL [   0.004s] (2/2) crate b\n"
    assert _declared("cargo").unpassed(text, "", ["crate a", "crate b"]) == {"crate b": "failed"}


def test_go_vouches_for_no_name_that_was_skipped_or_may_not_have_been_built():
    both = "--- PASS: a (0.00s)\n--- SKIP: a (0.00s)\n--- PASS: b (0.00s)\n"
    assert list(_declared("go").unpassed(both, "", ["a", "b"])) == ["a"]
    one = "--- PASS: b (0.00s)\nok  \tpkg/a\t0.01s\n"
    assert _declared("go").unpassed(one, "", ["b"]) == {}
    # whose `b` passed? the one that failed before may be gone from its package
    two = one + "ok  \tpkg/b\t0.01s\n"
    assert _declared("go").unpassed(two, "", ["b"]) == {"b": "not run"}
    emptied = one + "?   \tpkg/b\t[no test files]\n"
    assert _declared("go").unpassed(emptied, "", ["b"]) == {"b": "not run"}
    records = "\n".join(
        f'{{"Action":"pass","Package":"{pkg}","Test":"{name}"}}'
        for pkg, name in [("pkg/a", "x"), ("pkg/b", "b")]
    )
    assert _declared("go").unpassed(records, "", ["b"]) == {"b": "not run"}
    gone = '{"Action":"skip","Package":"pkg/a"}\n'  # its tests are gone: no record names one
    alone = '{"Action":"pass","Package":"pkg/b","Test":"b"}\n{"Action":"pass","Package":"pkg/b"}\n'
    assert _declared("go").unpassed(alone, "", ["b"]) == {}
    assert _declared("go").unpassed(gone + alone, "", ["b"]) == {"b": "not run"}
    broken = "--- PASS: b (0.00s)\nFAIL\tpkg/x [build failed]\n"
    assert _declared("go").unpassed(broken, "", ["b"]) == {"b": "not run"}


def test_a_whole_file_is_not_vouched_for_when_tests_were_deselected():
    report = '<testcase classname="t.test_a" name="test_x"/>'
    named = ["t/test_a.py", "t/test_a.py::test_x"]
    assert PytestRunner().unpassed("1 passed in 0.1s", report, named) == {}
    cut = PytestRunner().unpassed("1 passed, 1 deselected in 0.1s", report, named)
    assert cut == {"t/test_a.py": "not run"}


def test_a_test_that_passes_in_one_place_and_fails_in_another_did_not_pass():
    text = "--- PASS: a (0.00s)\n--- FAIL: a (0.00s)\n"
    assert _declared("go").unpassed(text, "", ["a"]) == {"a": "failed"}


def test_a_format_with_no_pass_line_vouches_for_nothing(tmp_path):
    runner = _declared("jest")
    assert runner.unpassed("PASS a.test.js\n", "", ["a"]) == {"a": "no per-test results"}
    assert runner.report_env({}, tmp_path / "r") == {}


def test_the_fake_follows_the_port():
    got = FakeTestRunner().unpassed("PASSED a\nFAILED b", "", ["a", "b", "c"])
    assert got == {"b": "failed", "c": "not run"}
