"""The test-runner package states each rule once (B-test-runner-duplication): one JSON-line
decoder that parses a line a single time, one way to read an invocation, one reading of the
`[test_runner]` section, one predicate for the pytest executable."""

from __future__ import annotations

import json
from types import SimpleNamespace

from ddflow.services import testrunner as TRN
from ddflow.services.testrunner import declared, formats, pytest_runner, shell


def test_go_decodes_each_json_line_once(monkeypatch):
    calls: list[str] = []
    real = json.loads

    def counting(text, *a, **kw):
        calls.append(text)
        return real(text, *a, **kw)

    monkeypatch.setattr(formats.json, "loads", counting)
    out = formats.go('{"Action":"fail","Package":"p","Test":"TestX"}\n')
    assert [r["id"] for r in out] == ["TestX"]
    assert len(calls) == 1


def test_the_json_line_decoder_is_shared():
    assert formats.json_record('{"a": 1}') == {"a": 1}
    assert formats.json_record("[1]") is None  # not an object
    assert formats.json_record("{broken") is None
    assert formats.json_record("plain text") is None
    assert [r["Test"] for r in formats.json_records('{"Test":"a"}\nnoise\n{"x":1}', "Test")] == [
        "a"
    ]


def test_pytest_appendability_reads_the_command_through_the_shared_shell_reading():
    assert not hasattr(pytest_runner, "is_compound")  # one rule: shell.single_invocation
    runner = pytest_runner.PytestRunner()
    assert runner.appendable("uv run pytest -q")
    assert not runner.appendable("pytest && pytest")
    assert not runner.appendable("pytest -q --")
    assert not runner.appendable("pytest `x`")


def test_the_pytest_executable_predicate_is_one_function():
    assert shell.single_invocation("pytest -q") == ["pytest", "-q"]
    assert pytest_runner.is_pytest_word("/venv/bin/py.test")
    assert not pytest_runner.is_pytest_word("pytester")
    assert pytest_runner.pytest_at(["uv", "run", "pytest"]) == 2


def test_the_test_runner_section_is_read_in_one_place():
    assert declared.section_of(SimpleNamespace()) is None  # a stand-in without the section
    assert declared.section_of(None) is None
    section = SimpleNamespace(kind="go")
    assert declared.section_of(SimpleNamespace(test_runner=section)) is section
    TRN.activate(SimpleNamespace())  # no section: no failure regex, no error
    assert declared.from_config(SimpleNamespace()) is None
    assert TRN.resolve("go test ./...", SimpleNamespace()) is not None


def test_stops_early_and_explicitly_share_one_invocation_walk():
    go = declared.DeclaredRunner(declared.PRESETS["go"])
    assert go.stops_early("go test -failfast ./...") and go.stops_explicitly(
        "go test -failfast ./..."
    )
    assert go.stops_early("go test `x`") and go.stops_explicitly("go test `x`")  # cannot tell
    cargo = declared.DeclaredRunner(declared.PRESETS["cargo"])
    assert cargo.stops_early("cargo test") and not cargo.stops_explicitly("cargo test")
