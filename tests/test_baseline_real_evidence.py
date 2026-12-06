"""B3747ef9738: the REAL ci evidence of fix-Bb33b0f9b76 (tests/fixtures/baseline_real) stayed
'different'. `ddflow ci run` prints only the capped failure tails, so the gate that records it
never saw the whole offender lines pytest printed: `ci run` now prints them on one marker line
and the gate keeps them as `failed_details`."""

from __future__ import annotations

import json
from pathlib import Path

from ddflow.services import ci_marker as CM
from ddflow.services.gates import baseline_red as BR
from ddflow.services.gates import baseline_sig as BS
from ddflow.services.gates import runner as GR

FX = json.loads((Path(__file__).parent / "fixtures/baseline_real/b33_ratchet.json").read_text())
TID = FX["id"]


def _ci_stdout(lines: list[str], reason: str) -> str:
    """What `ddflow ci run` prints: its capped failure text, then the marker lines."""
    details = CM.details_line({TID: lines})
    return f"1 failing test(s):\n  FAILED {TID} - {reason}\n{details}\n"


def test_the_marker_carries_the_whole_lines_across_the_process_boundary():
    out = _ci_stdout(FX["branch_lines"], FX["branch_reason"])
    assert CM.parse_details(out) == {TID: FX["branch_lines"]}
    assert GR.output_evidence(out)["failed_details"] == {TID: FX["branch_lines"]}


def test_the_recorded_real_branch_is_a_strict_subset_of_main_not_a_new_offender():
    base_lines = [*FX["branch_lines"], *FX["main_extra_lines"]]
    base_reason = FX["branch_reason"]
    branch = GR.output_evidence(_ci_stdout(FX["branch_lines"], FX["branch_reason"]))
    base = GR.output_evidence(_ci_stdout(base_lines, base_reason))
    assert "..." in branch["failed_reasons"][TID]
    assert not BR._differs(TID, BR._failure_sigs(branch), BR._base_signatures(base, [TID]))
    extra = {"failed_details": {TID: [*base_lines, "pkg/new.py is 99999 bytes"]}}
    worse = {**branch, **extra}
    assert BR._differs(TID, BR._failure_sigs(worse), BR._base_signatures(base, [TID]))


def test_without_the_marker_the_real_evidence_stays_different():
    """What the recorded gate had: no failed_details, only the cut reason on both sides."""
    out = f"FAILED {TID} - {FX['branch_reason']}\n"
    ev = GR.output_evidence(out)
    assert "failed_details" not in ev and "..." in ev["failed_reasons"][TID]
    base = GR.output_evidence(out.replace("32985", "32986"))
    assert BR._differs(TID, BR._failure_sigs(ev), BR._base_signatures(base, [TID]))


def test_the_printed_marker_wins_over_the_capped_tail_of_the_same_output():
    capped = ["AssertionError: r-small-files:", "ddflow/api/gates/_run.py is 32985 bytes"]
    out = (
        f"1 failing test(s):\n  FAILED {TID} - {FX['branch_reason']}\n"
        "=== FAILURES ===\n___ test_no_new_oversized_file_and_no_baselined_file_grew ___\n"
        + "\n".join("E   " + x for x in capped)
        + "\n"
        + CM.details_line({TID: FX["branch_lines"]})
        + "\n"
    )
    assert GR.output_evidence(out)["failed_details"][TID] == FX["branch_lines"]


def test_an_oversized_or_malformed_marker_is_ignored():
    assert CM.details_line({TID: ["x" * 300] * 1000}) == ""
    assert CM.parse_details(CM.DETAILS_MARKER + "not json") == {}
    assert CM.parse_details(CM.DETAILS_MARKER + json.dumps({TID: "not a list"})) == {}


def test_uncompared_says_why():
    reasons = BS.uncompared_why(
        ids=["a", "b", "c"],
        known={"a": True, "b": True, "c": False},
        before={"a": "x", "b": "y", "c": "z"},
        onbase={"a": "x"},
    )
    assert "base" in reasons["b"] and "passes on the base" in reasons["c"]
    assert "a" not in reasons
