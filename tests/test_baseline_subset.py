"""Bug B49da193978: a test the base fails with N detail lines (a ratchet's offender list) that the
branch fails with a strict SUBSET of them is an improvement, still baseline-red, not a new
offender. The rule reads only line sets, so it holds for any runner's failure text."""

from __future__ import annotations

from ddflow.services.gates import baseline_red as BR

BASE = "size ratchet failed\n  a.cpp 900\n  b.rs 800\n  c.go 700"


def _differs(branch: str, base: str = BASE) -> bool:
    return BR._differs("t::x", {"t::x": branch}, {"t::x": base})


def test_a_strict_subset_of_the_base_offender_lines_is_not_a_new_offender():
    assert not _differs("size ratchet failed\n  a.cpp 900\n  c.go 700")


def test_an_added_offender_line_is_still_a_new_offender():
    assert _differs(BASE + "\n  d.js 600")


def test_a_replaced_offender_line_is_still_a_new_offender():
    assert _differs("size ratchet failed\n  a.cpp 900\n  z.js 1")


def test_single_line_texts_that_differ_still_differ():
    assert _differs("boom 1", "boom 2")
