"""B8d0932160e: the caps on the whole failure lines a gate keeps (`failed_details`) and on the
`ddflow-ci-details` marker are `[ci]` knobs whose defaults are the old constants."""

from __future__ import annotations

import pytest

from ddflow.config import Config
from ddflow.services import ci_marker as CM
from ddflow.services import flakes as F
from ddflow.services.gates import runner as GR
from ddflow.services.testrunner import pytest_details as PD

TID = "tests/test_ratchet.py::test_no_new_oversized_file"


def _out(offenders: list[str], width: int = 0) -> str:
    lines = "\n".join(f"E         {o}" for o in offenders)
    whole = "', '".join(offenders)
    cut = "assert not ['" + whole[:30] + "..." + whole[-10:] + "']"
    return (
        "=== FAILURES ===\n___ test_no_new_oversized_file ___\n\n"
        f"E       AssertionError: r:\n{lines}\nE       {cut}\n\n"
        "t.py:1: AssertionError\n=== short test summary info ===\n"
        f"FAILED {TID} - {cut}\n1 failed in 1s\n"
    )


def _cfg(tmp_path, **ci) -> Config:
    body = "[ci]\n" + "".join(f"{k} = {v}\n" for k, v in ci.items())
    (tmp_path / ".ddflow").mkdir(exist_ok=True)
    (tmp_path / ".ddflow" / "config.toml").write_text(body)
    return Config.load(tmp_path)


def test_the_defaults_are_the_old_constants(tmp_path):
    ci = Config.load(tmp_path).ci
    assert (ci.detail_lines, ci.detail_chars, ci.detail_tests) == (
        PD.DETAIL_LINES,
        PD.DETAIL_CHARS,
        PD.DETAIL_TESTS,
    )
    assert ci.details_max_chars == CM.DETAILS_MAX_CHARS


def test_the_line_cap_decides_whether_a_section_is_kept(tmp_path):
    many = [f"pkg/m{i}.cpp is {i} bytes" for i in range(12)]
    assert TID not in F.failure_evidence(_out(many), _cfg(tmp_path, detail_lines=5)).get(
        "failed_details", {}
    )
    assert TID in F.failure_evidence(_out(many), _cfg(tmp_path, detail_lines=40))["failed_details"]


def test_the_character_cap_decides_whether_a_section_is_kept(tmp_path):
    long = ["x" * 120, "y" * 120]
    assert "failed_details" not in F.failure_evidence(_out(long), _cfg(tmp_path, detail_chars=100))
    assert "failed_details" in F.failure_evidence(_out(long), _cfg(tmp_path, detail_chars=200))


def test_the_test_cap_decides_how_many_tests_keep_details():
    text = _out(["a", "b"]).replace("1 failed", "2 failed")
    reasons = {f"t.py::test_{n}": "assert not ['a...b']" for n in range(3)}
    assert PD.failure_details(text, reasons, tests=0) == {}
    assert PD.failure_details(text, reasons, lines=1) == {}


def test_the_marker_cap_decides_whether_the_line_is_printed():
    details = {TID: ["a" * 50, "b" * 50]}
    assert CM.details_line(details, max_chars=50) == ""
    assert CM.details_line(details, max_chars=10_000).startswith(CM.DETAILS_MARKER)
    assert CM.details_line(details) == CM.details_line(details, max_chars=CM.DETAILS_MAX_CHARS)


def test_the_gate_output_evidence_reads_the_caps(tmp_path):
    many = [f"pkg/m{i}.cpp is {i} bytes" for i in range(12)]
    assert "failed_details" not in GR.output_evidence(_out(many), _cfg(tmp_path, detail_lines=5))
    assert "failed_details" in GR.output_evidence(_out(many), _cfg(tmp_path, detail_lines=40))


@pytest.mark.parametrize(
    "knob,bad", [("detail_lines", -1), ("detail_chars", 10**9), ("details_max_chars", -5)]
)
def test_a_cap_is_bounded(tmp_path, knob, bad):
    with pytest.raises(Exception):  # noqa: B017 - the config layer's own error type
        _cfg(tmp_path, **{knob: bad})


def test_ci_run_prints_the_details_line_only_within_the_configured_cap(tmp_path):
    from types import SimpleNamespace

    from ddflow.api import cirun

    res = SimpleNamespace(scope=None, run=None, failures={"failed_details": {TID: ["a" * 50] * 4}})
    for cap, printed in ((100, False), (10_000, True)):
        data: dict = {}
        cirun._marker_lines(data, res, _cfg(tmp_path, details_max_chars=cap))
        assert ("details_line" in data) is printed
