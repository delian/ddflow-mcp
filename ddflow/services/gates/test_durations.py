"""Folding a gate's junit report into the per-test duration rollup."""

from __future__ import annotations

from ..perf import testtimes


def capture_test_durations(repo, item_id: str, gate: str, xml_report: str, workers: int) -> dict:
    """PM-test-durations: parse a gate's junit report, fold the per-test durations into the
    local ring, and return only the ROLLUP (count, top slowest, per-file totals, skew,
    serial-equivalent seconds, critical-path floor) to ride the gate's evidence. The runner's
    own pytest/junit output feeds this; other stacks plug the same parse_junit port. A report
    that cannot be parsed is ``{"unavailable": True}``, never zero."""
    try:
        cases = testtimes.parse_junit(xml_report)
        testtimes.fold(cases, repo, gate)
        return testtimes.rollup(cases, workers)
    except (OSError, ValueError, SyntaxError):  # ElementTree.ParseError is a SyntaxError
        return {"unavailable": True, "item": item_id, "gate": gate}
