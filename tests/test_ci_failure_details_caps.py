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


def _many(n: int, lines: int = 6, width: int = 5) -> str:
    """`n` failing tests, each with a failure section of `lines` E lines of `width` chars."""
    sections, summary = [], []
    for i in range(n):
        body = "\n".join(f"E       {chr(97 + j) * width}" for j in range(lines))
        sections.append(f"___ test_n{i} ___\n\n{body}\n\nt.py:1: AssertionError\n")
        summary.append(f"FAILED t.py::test_n{i} - AssertionError: boom {i}")
    return (
        "=== FAILURES ===\n"
        + "".join(sections)
        + "=== short test summary info ===\n"
        + "\n".join(summary)
        + f"\n{n} failed in 1s\n"
    )


def test_the_failed_test_cap_is_configurable(tmp_path):
    out = _many(5)
    assert len(F.failure_evidence(out)["failed_tests"]) == 5
    ev = F.failure_evidence(out, _cfg(tmp_path, max_failed_tests=2))
    assert ev["failed_tests"] == ["t.py::test_n0", "t.py::test_n1"]
    assert ev["failed_tests_more"] == 3


def test_the_tail_caps_are_configurable(tmp_path):
    out = _many(4)
    assert len(F.failure_evidence(out)["failure_tails"]) == 4
    assert len(F.failure_evidence(out, _cfg(tmp_path, max_tails=1))["failure_tails"]) == 1
    tail = F.failure_evidence(out, _cfg(tmp_path, tail_lines=2))["failure_tails"][0]["tail"]
    assert len(tail.splitlines()) == 2
    tail = F.failure_evidence(out, _cfg(tmp_path, line_chars=3))["failure_tails"][0]["tail"]
    assert {len(x) for x in tail.splitlines()} == {3}


def test_the_error_reason_is_cut_at_the_configured_line_width(tmp_path):
    out = (
        "=== ERRORS ===\n___ ERROR at setup of test_e ___\n\nE       " + "z" * 60 + "\n\n"
        "=== short test summary info ===\nERROR t.py::test_e\n1 error in 1s\n"
    )
    assert len(F.failure_evidence(out)["errored_reasons"]["t.py::test_e"]) == 60
    ev = F.failure_evidence(out, _cfg(tmp_path, line_chars=20))
    assert 0 < len(ev["errored_reasons"]["t.py::test_e"]) <= 20  # the tail line, marker included


def test_printed_details_obey_the_caps_too(tmp_path):
    """Roborev: a marker printed by `ci run` must not bypass detail_tests / detail_lines."""
    out = _many(3).replace("AssertionError: boom", "assert not ['a', 'b...")
    printed = CM.details_line({f"t.py::test_n{i}": ["head", "x", "y"] for i in range(3)})
    text = out + printed + "\n"
    assert len(F.failure_evidence(text, _cfg(tmp_path))["failed_details"]) == 3
    kept = F.failure_evidence(text, _cfg(tmp_path, detail_tests=1))["failed_details"]
    assert len(kept) == 1
    assert "failed_details" not in F.failure_evidence(text, _cfg(tmp_path, detail_tests=0))
    kept = F.failure_evidence(text, _cfg(tmp_path, detail_lines=2))
    assert all(len(v) <= 2 for v in kept.get("failed_details", {}).values())


def test_the_detail_tests_cap_applies_to_sections_read_from_the_output(tmp_path):
    out = _many(3, lines=2).replace("AssertionError: boom", "assert not ['a', 'b...")
    assert len(F.failure_evidence(out, _cfg(tmp_path))["failed_details"]) == 3
    assert len(F.failure_evidence(out, _cfg(tmp_path, detail_tests=1))["failed_details"]) == 1


def test_the_detail_tests_cap_holds_over_both_sources_together(tmp_path):
    """Roborev 7096: sections read from the output and a printed marker of other ids."""
    out = _many(3, lines=2).replace("AssertionError: boom", "assert not ['a', 'b...")
    printed = CM.details_line({"t.py::test_n2": ["head", "x", "y"]})
    got = F.failure_evidence(out + printed + "\n", _cfg(tmp_path, detail_tests=1))
    assert len(got["failed_details"]) == 1


def test_a_zero_tail_cap_keeps_no_lines_not_all_of_them():
    assert F.failure_tails(_many(1), F.Caps(tail_lines=0))[0]["tail"] == ""


def test_a_printed_line_wins_when_the_test_cap_is_one(tmp_path):
    out = _many(3, lines=2).replace("AssertionError: boom", "assert not ['a', 'b...")
    printed = CM.details_line({"t.py::test_n2": ["head", "x", "y"]})
    got = F.failure_evidence(out + printed + "\n", _cfg(tmp_path, detail_tests=1))
    assert list(got["failed_details"]) == ["t.py::test_n2"]


def test_gate_output_tail_uses_ci_tail_chars_Bb781ce5207(tmp_path):
    """A gate's evidence tail follows the same configurable output bound as a ci run."""
    text = "begin" + "x" * 145 + "end"
    assert GR.output_evidence(text, _cfg(tmp_path, tail_chars=100))["tail"] == text[-100:]
