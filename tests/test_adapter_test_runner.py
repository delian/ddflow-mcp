"""The `TestRunner` port: what every adapter does (CONFORMANCE), and the declared kinds."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.test_runner import FakeTestRunner
from ddflow.adapters.test_runner import Caps
from ddflow.adapters.test_runner import TestRunner as Port
from ddflow.services.testrunner import PYTEST, DeclaredRunner, Spec, other_failures, resolve
from ddflow.services.testrunner.declared import PRESETS


def satisfies_port(runner: Port) -> None:
    """Structural check: the port is not runtime_checkable (it declares `name`)."""
    members = [n for n, v in vars(Port).items() if callable(v) and not n.startswith("_")]
    for m in members:  # defined by the adapter itself, not merely inherited as the port's stub
        impl = getattr(type(runner), m, None)
        assert callable(impl) and impl is not vars(Port)[m], f"{m} is not implemented"
    assert isinstance(runner.name, str) and isinstance(runner.caps, Caps)


def conformance(runner: Port, command: str, ids: list[str], root: Path) -> None:
    """What every runner promises about a command it recognises."""
    satisfies_port(runner)
    assert runner.recognizes(command)
    assert not runner.recognizes("true")
    narrowed = runner.narrow(command, ids, root)
    assert bool(narrowed) == runner.caps.can_narrow_by_id, "narrow() and can_narrow_by_id disagree"
    for one in ids if narrowed else ():
        assert one in narrowed or re.escape(one) in narrowed or shlex.quote(one) in narrowed
    assert isinstance(runner.stops_early(command), bool)
    assert isinstance(runner.stops_explicitly(command), bool)
    lifted = runner.lift_fail_fast(command, {})
    assert lifted is None or (isinstance(lifted[0], str) and isinstance(lifted[1], dict))
    assert runner.failures("nothing to see here") == []
    assert runner.counts("nothing to see here") == {}
    assert runner.loosen(ids) and runner.names(ids[0], ids[0])
    assert runner.listed_ids("") == set()


_CASES = {"fake": ("fake-test", ["a", "b"]), "pytest": ("uv run pytest -q", ["tests/a.py::t"])}


def _cases(runner: Port) -> None:
    command, ids = _CASES[runner.name]
    conformance(runner, command, ids, Path("."))


#: Read by the generic contract test (tests/test_ports_contract.py): the same cases run against
#: the default real adapter (pure text in and out, nothing to script) and the registered fake.
CONFORMANCE = {"TestRunner": {"real": lambda monkeypatch: PYTEST, "cases": _cases}}


def test_the_fake_conforms(tmp_path):
    conformance(FakeTestRunner(), "fake-test", ["a", "b"], tmp_path)
    assert FAKES["TestRunner"] is FakeTestRunner


def test_pytest_conforms(tmp_path):
    conformance(PYTEST, "uv run pytest -q", ["tests/a.py::t"], tmp_path)


@pytest.mark.parametrize(
    ("kind", "command", "ids"),
    [
        ("go", "go test ./...", ["TestA"]),
        ("cargo", "cargo nextest run", ["a::t"]),
        ("jest", "npx vitest run", ["a_b"]),
        ("ctest", "ctest --output-on-failure", ["t1"]),
    ],
)
def test_the_built_in_kinds_conform_and_are_found_by_command(kind, command, ids, tmp_path):
    runner = DeclaredRunner(PRESETS[kind])
    conformance(runner, command, ids, tmp_path)
    assert resolve(command).name == kind


def test_a_command_no_kind_recognises_has_no_runner():
    assert resolve("make check") is None and resolve("") is None


def test_mixed_stack_commands_each_name_their_runner():
    assert resolve("pytest -q").name == "pytest"
    assert resolve("go test ./... && pytest").name == "pytest"  # first kind that names it
    assert resolve("cd web && npx jest --ci").name == "jest"
    assert resolve("cargo test --workspace").name == "cargo"


def test_cargo_stops_by_default_and_go_does_not(tmp_path):
    cargo, go = DeclaredRunner(PRESETS["cargo"]), DeclaredRunner(PRESETS["go"])
    assert cargo.stops_early("cargo test") and not cargo.stops_early("cargo test --no-fail-fast")
    assert not go.stops_early("go test ./...") and go.stops_early("go test -failfast ./...")
    assert cargo.lift_fail_fast("cargo test", {})[0].endswith("--no-fail-fast")
    assert DeclaredRunner(PRESETS["jest"]).lift_fail_fast("jest --bail", {}) is None
    assert DeclaredRunner(PRESETS["jest"]).lift_fail_fast("jest", {}) is not None


def test_unreadable_shell_syntax_stops_early_and_is_not_appendable():
    go = DeclaredRunner(PRESETS["go"])
    assert go.stops_early("go test `x`")
    assert not go.appendable("go test ./... && go vet") and go.appendable("go test ./...")


def test_failures_are_read_from_each_formats_own_marker_lines():
    go = "--- FAIL: TestA (0.00s)\nFAIL\tpkg\t0.01s\nFAIL\tother [build failed]\n"
    ids = {r["id"]: r["kind"] for r in other_failures(go)}
    assert ids == {"TestA": "FAILED", "other": "ERROR"}
    assert [r["id"] for r in other_failures("test m::t ... FAILED\ntest m::u ... ok\n")] == ["m::t"]
    assert [r["id"] for r in other_failures("  ● Suite > does it\n")] == ["Suite > does it"]
    ct = "The following tests FAILED:\n\t  3 - t3 (Failed)\n\t  5 - t5 (Timeout)\n\nErrors while"
    assert [r["id"] for r in other_failures(ct)] == ["t3", "t5"]
    assert [r["id"] for r in other_failures("not ok 2 - b\nok 1 - a\nnot ok 3 - c # SKIP x\n")] == [
        "b"
    ]
    xml = (
        '<testsuite><testcase classname="k" name="a"/>'
        '<testcase classname="k" name="b"><failure message="boom"/></testcase>'
        '<testcase name="c"><error message="e"/></testcase></testsuite>'
    )
    assert {(r["id"], r["kind"]) for r in other_failures(xml)} == {
        ("k.b", "FAILED"),
        ("c", "ERROR"),
    }


def test_a_declared_runner_narrows_lists_and_reads_a_regex(tmp_path):
    spec = Spec(
        "custom", match=r"\bmake check\b", narrow="{command} ONLY={ids}",
        collect="{command} LIST={ids}", result_format="regex",
        failure_regex=r"^FAIL (?P<id>\S+): (?P<why>.*)$", pass_regex=r"^PASS ",
    )  # fmt: skip
    runner = DeclaredRunner(spec)
    assert runner.narrow("make check", ["a", "b c"], tmp_path) == "make check ONLY=a 'b c'"
    assert runner.collect_command("make check", ["a"], tmp_path) == "make check LIST=a"
    assert runner.failures("FAIL x: boom\nPASS y\n") == [
        {"id": "x", "why": "boom", "kind": "FAILED"}
    ]
    assert runner.counts("PASS a\nPASS b\nFAIL x: boom\n") == {"passed": 2, "failed": 1}
    assert not runner.recognizes("make test") and runner.narrow("make test", ["a"], tmp_path) == ""
    assert runner.lift_fail_fast("make check", {}) == ("make check", {})


def test_findings_of_the_formats(tmp_path):
    xml = (
        '<testsuites><testsuite name="a"><testcase classname="t" name="t1"><failure message="x"/>'
        '</testcase></testsuite><testsuite name="b"><testcase classname="t" name="t2">'
        '<failure message="y"/></testcase></testsuite></testsuites>'
    )
    assert [r["id"] for r in other_failures(xml)] == ["t.t1", "t.t2"]  # both suites
    ct = "The following tests FAILED:\n\t  1 - my test (Failed)\n\t  2 - other (Timeout)\n"
    assert [r["id"] for r in other_failures(ct)] == ["my test", "other"]
    doc = "test src/lib.rs - add (line 3) ... FAILED\n"
    assert [r["id"] for r in other_failures(doc)] == ["src/lib.rs - add (line 3)"]
    js = '{"Action":"run","Test":"TestX"}\n{"Action":"fail","Package":"p","Test":"TestX"}\n'
    assert [r["id"] for r in other_failures(js)] == ["TestX"]
    from ddflow.services.testrunner.pytest_failures import pytest_failures

    got = pytest_failures(
        "FAILED tests/x.py::test_y[a - b] - AssertionError: boom\n"
        "FAIL: test_even (__main__.N.test_even) [i=1]\n"
    )
    assert [r["id"] for r in got] == ["tests/x.py::test_y[a - b]", "__main__.N.test_even"]
    assert got[0]["why"] == "AssertionError: boom"


def test_a_declared_runner_stop_cannot_be_lifted_without_a_switch(tmp_path):
    spec = Spec("custom", match=r"\brun\b", stops_by_default=True)
    runner = DeclaredRunner(spec)
    assert runner.stops_early("run") and runner.lift_fail_fast("run", {}) is None


def test_narrowing_goes_on_one_invocation_and_quotes_the_ids(tmp_path):
    ctest = DeclaredRunner(PRESETS["ctest"])
    assert ctest.narrow("ctest | tee log", ["a"], tmp_path) == ""
    got = ctest.narrow("ctest", ["it's"], tmp_path)
    assert shlex.split(got)[-1] == "^(it's)$"  # the shell hands over the id intact
    cargo = DeclaredRunner(PRESETS["cargo"])
    assert cargo.narrow("cargo test", ["a::t", "b::u"], tmp_path) == "cargo test -- a::t b::u"
    lifted = cargo.lift_fail_fast("cargo test -- --nocapture", {})
    assert lifted == ("cargo test --no-fail-fast -- --nocapture", {})  # before `--`: cargo's own
    assert ctest.collect_command("ctest", [], tmp_path) == ""


def test_reports_per_test_follows_the_reader_that_exists(tmp_path):
    assert not DeclaredRunner(Spec("c", match="x", result_format="bogus")).caps.reports_per_test
    assert not DeclaredRunner(Spec("c", match="x")).caps.reports_per_test
    spec = Spec("c", match="x", failure_regex=r"^F (?P<id>\S+)")
    runner = DeclaredRunner(spec)
    assert runner.caps.reports_per_test and runner.failures("F a\n")[0]["id"] == "a"


def test_ids_join_with_the_declared_separator(tmp_path):
    spec = Spec("c", match="x", narrow="{command} --tests={ids}", id_separator=",")
    assert DeclaredRunner(spec).narrow("x", ["a", "b"], tmp_path) == "x --tests=a,b"


def test_a_listing_names_the_ids_not_the_runners_chatter():
    runner = DeclaredRunner(PRESETS["ctest"])
    out = "Test project /tmp/b\n  Test #1: Math.Add\n  Test #2: Math.Sub\n\nTotal Tests: 2\n"
    assert runner.listed_ids(out) == {"Math.Add", "Math.Sub"}


def test_pytest_readings_that_look_wrong_but_are_right(tmp_path):
    from ddflow.services.testrunner.pyproject import _XDIST_CHOSEN, uses_pytest

    assert not PYTEST.stops_early("pytest -rx -q")  # -rx is a summary selector
    assert not _XDIST_CHOSEN.search("python -m pytest -q --no-header")
    assert PYTEST.stops_early("pytest -x -q # unit tests") or not PYTEST.appendable(
        "pytest -x -q # unit tests"
    )
    (tmp_path / "pyproject.toml").write_text('dependencies = ["pytest>=7.0"]\n')
    assert uses_pytest(tmp_path)
    assert PYTEST.tests_failed({"exit": 1}) and not PYTEST.tests_failed({"exit": 4})
    assert PYTEST.not_found({"exit": 4}) and PYTEST.not_found({"exit": "4"})
    assert PYTEST.narrow("pytest -q", ["tests::my_test"], tmp_path) == ""  # a Rust id
    assert PYTEST.narrow("pytest -k 'x", ["a.py"], tmp_path) == ""  # unreadable command
    assert PYTEST.names("tests/a.py::TestA", "tests/a.py::TestA::test_x")  # class setup error
    (tmp_path / "t.py").write_text("def test_x():\n    pass\n")
    assert PYTEST.locate(tmp_path, "t.py::test_x[a::b]") == "t.py::test_x[a::b]"
    (tmp_path / "ci").mkdir()
    (tmp_path / "ci/p.ini").write_text("[pytest]\naddopts = --ignore=tests/slow\n")
    assert PYTEST.hides_paths("pytest -c ci/p.ini", {}, tmp_path)
    assert PYTEST.collect_command("pytest -q", ["t.py"], tmp_path).endswith("-m '' -k ''")
    assert PYTEST.listed_ids("t.py::a\n2 tests collected in 0.01s\n") >= {"t.py::a"}


def test_an_unreadable_config_gives_no_runner_and_the_cache_is_bounded(tmp_path, monkeypatch):
    from ddflow.services import testrunner as TRN

    def boom(root):
        raise ValueError("bad toml")

    monkeypatch.setattr(TRN.Config, "load", boom)
    assert TRN.resolve("pytest -q", None, tmp_path / "x") is None  # not a guessed pytest
    monkeypatch.setattr(TRN, "_CACHE_MAX", 2)
    for i in range(5):
        TRN.config_for(tmp_path / f"r{i}")
    assert len(TRN._CFG_CACHE) <= 2


def test_the_failure_regex_is_per_context_and_a_bad_pattern_is_refused():
    import contextvars

    from ddflow.config import Config
    from ddflow.services import testrunner as TRN

    cfg = Config.load()
    cfg.test_runner.failure_regex = r"^F (?P<id>\S+)"
    contextvars.copy_context().run(TRN.activate, cfg)
    assert [r["id"] for r in other_failures("F a\n")] == []  # another context never saw it

    def here():
        TRN.activate(cfg)
        return [r["id"] for r in other_failures("F a\n")]

    assert contextvars.copy_context().run(here) == ["a"]
    from ddflow.config_sections.test_runner import _regex

    assert _regex("(") != "" and _regex("^ok") == ""


def test_the_whole_suite_proof_with_no_runner_is_unavailable(tmp_path):
    from ddflow.services import red_proof as RP
    from ddflow.services.gates.defs import GateDef

    run = {"cfg": None, "runner": None, "red_digests": {}}
    got = RP._run_suite(tmp_path, GateDef(id="unit_tests", command="make check"), [], set(), run)
    assert got["result"] == RP.UNAVAILABLE
    got = RP._run_named(tmp_path, GateDef(id="unit_tests", command="make check"), ["a"], set(), run)
    assert got["result"] == RP.UNAVAILABLE


def test_round_two_readings(tmp_path):
    from ddflow.services.testrunner.formats import json_lines
    from ddflow.services.testrunner.pytest_runner import fail_fast

    assert [
        r["id"] for r in other_failures("  ● Console\n  ● Dashboard > renders Console panel\n")
    ] == ["Dashboard > renders Console panel"]
    xml = '<testcase classname="S" name="reads &amp; writes"><failure message="b"/></testcase>'
    assert other_failures(xml)[0]["id"] == "S.reads & writes"
    assert fail_fast("pytest -x > --maxfail=0") and not fail_fast("pytest -x -q > o --maxfail=0")
    read = json_lines("T", "A", "bad")
    assert [r["id"] for r in read('{"A":"bad","T":"x"}\n{"A":"ok","T":"y"}\nnot json\n')] == ["x"]
    spec = Spec("c", match="x", result_format="json-lines")
    assert DeclaredRunner(spec).caps.reports_per_test
    nextest = DeclaredRunner(PRESETS["cargo"])
    assert nextest.tests_failed({"exit": 100}) and nextest.tests_failed({"exit": 101})
    assert not nextest.tests_failed({"exit": 1})
    assert PYTEST.appendable("pytest -q --maxfail=1")  # `--maxfail=1` is no bare `--`


def test_a_pass_that_ran_no_test_is_no_pass_and_an_unliftable_stop_is_partial(tmp_path):
    from ddflow.services import red_proof as RP
    from ddflow.services import red_proof_exec as RPE
    from ddflow.services.ci import member_probe as MP
    from ddflow.services.gates.defs import GateDef

    spec = Spec("c", match=r"\bsuite\b", stops_by_default=True, failure_regex=r"^F (?P<id>\S+)")
    runner = DeclaredRunner(spec)
    assert runner.ran_nothing("") and not runner.ran_nothing("F a\n")
    assert not PYTEST.ran_nothing("")
    calls = []

    def fake_gate(gdef, cwd, **kw):
        calls.append(gdef.command)
        return "failed", {"exit": 1, "tail": "F a\n", "failed_tests": ["a"]}

    from unittest import mock

    with mock.patch.object(RPE.G, "run_command_gate", fake_gate):
        run = {"cfg": None, "runner": runner}
        got = RP._execute(tmp_path, GateDef(id="unit_tests", command="suite"), "suite", run)
    assert got[0] == RP.PARTIAL and calls == ["suite"]  # stops at the first failure, not liftable
    assert MP.command_runner  # the factory exists; the ran-nothing branch is covered below


def test_round_three_readings(tmp_path):
    from ddflow.config_sections.test_runner import _regex_with_id
    from ddflow.services.testrunner.declared import DeclaredRunner as D
    from ddflow.services.testrunner.pytest_failures import pytest_failures

    row = pytest_failures("FAILED tests/x.py::test_a - AssertionError: got x[1]\n")[0]
    assert row["id"] == "tests/x.py::test_a" and row["why"] == "AssertionError: got x[1]"
    ctest = D(PRESETS["ctest"])
    assert ctest.listed_ids("Test project /b\n  Test #1: a\nTotal Tests: 1\n") == {"a"}
    go = D(PRESETS["go"])
    assert go.listed_ids("TestA\nok  \tpkg\t0.01s\n? \tpkg\t[no test files]\n") == {"TestA"}
    assert PYTEST.narrow("pytest -q", ["docs/a.txt::x"], tmp_path) != ""
    assert PYTEST.narrow("pytest -q", ["tests::my_test"], tmp_path) == ""
    xml = (
        '<testcase classname="C" name=""><system-out>&lt;failure&gt; <failure/></system-out></testcase>'
        '<testcase classname="C" name="b"><failure message="m"/></testcase>'
    )
    assert [r["id"] for r in other_failures(xml)] == ["C.b"]
    build = '{"ImportPath":"p [p.test]","Action":"fail"}\n'
    assert other_failures(build)[0]["kind"] == "ERROR"
    assert _regex_with_id("^F (?P<id>x)") == "" and _regex_with_id("^F x") != ""
    assert _regex_with_id("") == "" and _regex_with_id("(") != ""
    assert D(Spec("c", match="x")).lift_fail_fast("x | tee log", {}) == ("x | tee log", {})
    assert D(PRESETS["jest"]).lift_fail_fast("jest -- --bail", {}) is None


def test_descriptor_redirections_keep_the_options_after_them(tmp_path):
    from ddflow.services.testrunner.pytest_runner import fail_fast

    assert fail_fast("pytest -x 2>&1") and fail_fast("pytest -x >&2")
    assert not fail_fast("pytest -x 2>&1 --maxfail=0")  # the option after `2>&1` still counts
    assert not fail_fast("pytest -x >&2 --maxfail=0")
    assert PYTEST.listed_ids("t.py::a\n\n2 tests collected in 0.01s\nno tests collected\n") == {
        "t.py::a"
    }
    assert FakeTestRunner().ran_nothing("0 passed") and not FakeTestRunner().ran_nothing(
        "10 passed"
    )


def test_round_four_readings():
    """Green runs of summary-less formats ran tests; redirections, packages and jest headers read."""
    from ddflow.config_sections.test_runner import _regex_with_id
    from ddflow.services.testrunner.formats import go, jest, junit
    from ddflow.services.testrunner.pytest_runner import _without_redirections as strip

    ctest = DeclaredRunner(PRESETS["ctest"])
    assert not ctest.ran_nothing(
        "1/1 Test #1: A ...   Passed\n100% tests passed, 0 tests failed out of 1"
    )
    assert ctest.ran_nothing("")
    assert not DeclaredRunner(PRESETS["go"]).ran_nothing(
        '{"Action":"pass","Package":"p","Test":"T"}'
    )
    assert not DeclaredRunner(Spec("j", match="x", result_format="junit-xml")).ran_nothing(
        '<testsuite tests="1"><testcase name="a"/></testsuite>'
    )
    jl = DeclaredRunner(Spec("j", match="x", result_format="json-lines"))
    assert jl.ran_nothing("Running suite...\n") and not jl.ran_nothing(
        '{"Test":"a","Action":"pass"}'
    )
    assert strip("pytest -q 2>&1 -x".split()) == ["pytest", "-q", "-x"]
    assert strip("pytest -q > /tmp/log -x".split()) == ["pytest", "-q", "-x"]
    assert strip("pytest -q &> --maxfail=0 -x".split()) == ["pytest", "-q", "-x"]
    assert [r["id"] for r in go('{"Action":"fail","Package":"p"}')] == ["p"]
    both = '{"Action":"fail","Package":"p","Test":"T"}\n{"Action":"fail","Package":"p"}'
    assert [r["id"] for r in go(both)] == ["T"]
    assert [r["id"] for r in jest("● Console\n● Console > renders\n")] == ["Console > renders"]
    xml = '<testcase name="a"><system-out/><failure message="m"/><system-err>x</system-err></testcase>'
    assert junit(xml)[0]["id"] == "a"
    cargo = DeclaredRunner(PRESETS["cargo"])
    assert cargo.lift_fail_fast("cargo test -- --nocapture", {})[0] == (
        "cargo test --no-fail-fast -- --nocapture"
    )
    assert _regex_with_id(["(?P<id>x)"]) != ""


def test_round_five_readings():
    from ddflow.services.testrunner import activate
    from ddflow.services.testrunner.counts import counts_of
    from ddflow.services.testrunner.readers import other_failures

    go = DeclaredRunner(PRESETS["go"])
    assert go.ran_nothing('{"Action":"pass","Package":"p"}\n')  # a package status, no test
    assert go.ran_nothing("ok  \tp\t0.01s [no tests to run]\n")
    assert not go.ran_nothing('{"Action":"run","Package":"p","Test":"T"}\n')
    assert counts_of("Tests: 1,000 passed, 1,000 total") == {"passed": 1000}
    assert counts_of("2 passed, 1 failed") == {"passed": 2, "failed": 1}

    class _Cfg:
        class test_runner:
            failure_regex = r"^A-FAIL (?P<id>\S+)"

    activate(_Cfg)
    assert [r["id"] for r in other_failures("A-FAIL x\n")] == ["x"]
    activate(None)  # a gate without a config clears the previous one's grammar
    assert other_failures("A-FAIL x\n") == []


def test_a_parameter_holding_a_bracket_and_a_dash_keeps_its_id():
    from ddflow.services.testrunner.pytest_failures import pytest_failures

    row = pytest_failures("FAILED tests/test_x.py::test_y[a] - b] - AssertionError: nope")[0]
    assert (row["id"], row["why"]) == ("tests/test_x.py::test_y[a] - b]", "AssertionError: nope")
    row = pytest_failures("FAILED tests/test_x.py::test_y[a] - AssertionError: x[1]")[0]
    assert (row["id"], row["why"]) == ("tests/test_x.py::test_y[a]", "AssertionError: x[1]")


def test_a_go_run_that_matched_no_test_ran_nothing():
    go = DeclaredRunner(PRESETS["go"])
    assert go.ran_nothing("testing: warning: no tests to run\nPASS\nok  \texample/p\t0.01s\n")
    assert not go.ran_nothing("--- PASS: TestA (0.00s)\nPASS\nok  \texample/p\t0.01s\n")


def test_round_six_readings():
    from ddflow.services.testrunner.formats import go

    ctest = DeclaredRunner(PRESETS["ctest"])
    assert ctest.ran_nothing("No tests were found!!!\n0% tests passed, 0 tests failed out of 0\n")
    assert not ctest.ran_nothing(
        "1/1 Test #1: A ... Passed\n100% tests passed, 0 tests failed out of 1"
    )
    two = (
        '{"Action":"fail","Package":"a","Test":"TestA"}\n{"Action":"fail","Package":"a"}\n'
        '{"Action":"fail","Package":"b"}\n'
    )
    assert [r["id"] for r in go(two)] == ["TestA", "b"]
    custom = DeclaredRunner(Spec("c", match="x", narrow="{command} {ids}", pass_regex=r"^PASS "))
    assert not custom.caps.reports_per_test
    assert custom.ran_nothing("0 passed\n") and not custom.ran_nothing("PASS a\n")


def test_a_lifted_default_stop_is_judged_complete_but_an_explicit_one_is_not():
    cargo = DeclaredRunner(PRESETS["cargo"])
    lifted, _ = cargo.lift_fail_fast("cargo test", {})
    assert cargo.stops_early("cargo test") and not cargo.stops_early(lifted)
    assert not cargo.stops_explicitly("cargo test")
    jest = DeclaredRunner(PRESETS["jest"])
    assert jest.stops_explicitly("jest --bail") and not jest.stops_explicitly("jest")
    assert PYTEST.stops_explicitly("pytest -x") and not PYTEST.stops_explicitly("pytest -q")


def test_round_seven_readings():
    from ddflow.services.testrunner import activate
    from ddflow.services.testrunner.pytest_failures import pytest_failures
    from ddflow.services.testrunner.readers import other_failures

    row = pytest_failures("FAILED tests/test_x.py::test_y[a] - AssertionError: unexpected ]")[0]
    assert (
        row["id"] == "tests/test_x.py::test_y[a]" and row["why"] == "AssertionError: unexpected ]"
    )
    hide = DeclaredRunner(Spec("c", match="x", ignore_pattern="--exclude"))
    assert hide.hides_paths("x", {"MY_OPTS": "--exclude tests/new"}, Path("."))
    assert not hide.hides_paths("x", {}, Path("."))

    class _Cfg:
        class test_runner:
            failure_regex = ""
            result_format = "json-lines"
            json_test_field = "name"
            json_status_field = "status"
            json_fail_value = "bad"

    activate(_Cfg)
    assert [r["id"] for r in other_failures('{"name":"case","status":"bad"}\n')] == ["case"]
    activate(None)


def test_a_quoted_separator_is_not_the_option_terminator():
    from ddflow.services.testrunner.declared import _with_option

    quoted = "cargo test -k 'a -- b'"
    assert _with_option(quoted, "--no-fail-fast") == f"{quoted} --no-fail-fast"
    assert _with_option("cargo test -- --nocapture", "--no-fail-fast") == (
        "cargo test --no-fail-fast -- --nocapture"
    )
    mixed = "cargo test -k 'a -- b' -- --nocapture"
    assert _with_option(mixed, "--no-fail-fast") == (
        "cargo test -k 'a -- b' --no-fail-fast -- --nocapture"
    )


def test_a_tab_before_the_separator_keeps_the_lifted_option_with_cargo():
    """B-test-runner-edge-tab-and-trailing: whitespace before `--` need not be a space."""
    from ddflow.services.testrunner.declared import _with_option

    assert _with_option("cargo test\t-- --nocapture", "--no-fail-fast") == (
        "cargo test --no-fail-fast\t-- --nocapture"
    )


def test_a_jest_test_named_console_is_a_failure_but_the_console_header_is_not():
    from ddflow.services.testrunner.formats import jest

    header = "  ● Console\n\n    console.log\n      hello\n\n  ● Dashboard > renders\n"
    assert [r["id"] for r in jest(header)] == ["Dashboard > renders"]
    failed = "  ● Console\n\n    expect(received).toBe(expected)\n\n      Expected: 1\n"
    assert [r["id"] for r in jest(failed)] == ["Console"]


def test_pytest_reads_a_run_that_collected_nothing_as_ran_nothing():
    assert PYTEST.ran_nothing("============ no tests ran in 0.01s ============\n")
    assert PYTEST.ran_nothing("0 passed in 0.01s\n")
    assert PYTEST.ran_nothing("=== no tests ran, 1 warning in 0.02s ===\n")
    assert PYTEST.ran_nothing("=== no tests ran in 1.02s (0:00:01) ===\n")
    assert PYTEST.ran_nothing("\x1b[33m=== no tests ran in 0.01s ===\x1b[0m\n")
    assert PYTEST.ran_nothing("\x1b[33m0 passed\x1b[0m in 0.01s\n")
    assert not PYTEST.ran_nothing("2 passed in 0.01s\n")
    assert not PYTEST.ran_nothing("")


def test_an_escaped_quote_does_not_move_the_separator():
    from ddflow.services.testrunner.declared import _with_option

    escaped = 'pytest -k "x and \\"slow -- api\\"" -- tests'
    assert _with_option(escaped, "-v") == 'pytest -k "x and \\"slow -- api\\"" -v -- tests'
    assert _with_option("pytest -k test\\'x -- tests", "-v") == "pytest -k test\\'x -v -- tests"


def test_no_tests_ran_in_a_tests_own_output_is_not_a_summary():
    out = "no tests ran printed by a test\nF\n1 failed, 3 passed in 0.5s\n"
    assert not PYTEST.ran_nothing(out)
    # nor a trailing line of a test's output, once the summary is past
    assert not PYTEST.ran_nothing("1 passed in 0.01s\nno tests ran printed by a test\n")
    assert not PYTEST.ran_nothing("1 passed in 0.01s\nno tests ran printed by a test in 0.02s\n")
    # B-test-runner-edge-tab-and-trailing: a prefix with trailing text is not a summary either.
    assert not PYTEST.ran_nothing("1 passed in 0.01s\nno tests ran in 0.02s plus more text\n")
    assert not PYTEST.ran_nothing("1 passed in 0.01s\nno tests ran in 0.02s ...\n")
    assert not PYTEST.ran_nothing(
        "1 passed in 0.01s\nno tests ran, output filtering complete in 0.02s\n"
    )
    assert PYTEST.ran_nothing("=== no tests ran, 1 warning, 2 deselected in 0.02s ===\n")


def test_a_console_test_failing_with_a_console_message_is_still_a_failure():
    from ddflow.services.testrunner.formats import jest

    text = "  ● Console\n\n    console.error: boom\n      at stack\n"
    assert [r["id"] for r in jest(text)] == ["Console"]


def test_a_trailing_separator_still_gets_the_option_before_it():
    from ddflow.services.testrunner.declared import _with_option

    assert _with_option("cargo test --", "--no-fail-fast") == "cargo test --no-fail-fast --"
    assert _with_option("cargo test -- ", "--no-fail-fast") == "cargo test --no-fail-fast -- "
    assert _with_option("cargo test --release", "--no-fail-fast") == (
        "cargo test --release --no-fail-fast"
    )


def test_a_pytest_run_that_only_deselected_or_skipped_ran_nothing():
    assert PYTEST.ran_nothing("2 deselected in 0.1s\n")
    assert PYTEST.ran_nothing("0 passed, 2 deselected in 0.1s\n")
    assert PYTEST.ran_nothing("1 skipped in 0.1s\n")
    assert not PYTEST.ran_nothing("1 passed, 2 deselected in 0.1s\n")
    assert not PYTEST.ran_nothing("1 failed, 1 skipped in 0.1s\n")
