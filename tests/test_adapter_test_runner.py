"""The `TestRunner` port: what every adapter does (CONFORMANCE), and the declared kinds."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.test_runner import FakeTestRunner
from ddflow.adapters.test_runner import Caps
from ddflow.adapters.test_runner import TestRunner as Port
from ddflow.services.testrunner import PYTEST, DeclaredRunner, Spec, other_failures, resolve
from ddflow.services.testrunner.declared import PRESETS


def conformance(runner: Port, command: str, ids: list[str], root: Path) -> None:
    """What every runner promises about a command it recognises."""
    assert isinstance(runner, Port) and isinstance(runner.caps, Caps)
    assert runner.recognizes(command)
    assert not runner.recognizes("true")
    narrowed = runner.narrow(command, ids, root)
    assert narrowed == "" or all(i.split("::")[-1] in narrowed or i in narrowed for i in ids)
    assert bool(narrowed) == runner.caps.can_narrow_by_id or not narrowed
    assert isinstance(runner.stops_early(command), bool)
    lifted = runner.lift_fail_fast(command, {})
    assert lifted is None or (isinstance(lifted[0], str) and isinstance(lifted[1], dict))
    assert runner.failures("nothing to see here") == []
    assert runner.counts("nothing to see here") == {}
    assert runner.loosen(ids) and runner.names(ids[0], ids[0])
    assert runner.listed_ids("") == set()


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
