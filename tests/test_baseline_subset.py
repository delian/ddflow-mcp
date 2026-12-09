"""Bug B49da193978: a test the base fails with N detail lines (a ratchet's offender list) that the
branch fails with a strict SUBSET of them is an improvement, still baseline-red, not a new
offender. The rule reads only line sets, so it holds for any runner's failure text."""

from __future__ import annotations

from types import SimpleNamespace

from ddflow.services.gates import baseline as BL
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


def test_a_replaced_offender_under_blanked_tree_roots_is_still_new():
    """Only the tree root is blanked, so the offender's own path keeps its identity."""
    base = "ratchet\n /tmp/ddflow-base.k3j2h1x9/ddflow/a.cpp 900\n /tmp/ddflow-base.k3j2h1x9/ddflow/b.rs 8"
    assert _differs("ratchet\n /tmp/ddflow-ci.h56ye4wg/ddflow/z.js 900", base)
    assert not _differs("ratchet\n /tmp/ddflow-ci.h56ye4wg/ddflow/a.cpp 900", base)


def test_a_text_cut_down_to_its_headline_is_not_an_improvement():
    assert _differs("size ratchet failed")
    assert _differs("other headline\n  a.cpp 900")


def test_a_repeated_headline_is_not_a_detail_line():
    assert _differs("size ratchet failed\nsize ratchet failed")


def test_a_count_in_the_headline_may_shrink_with_the_list():
    assert not _differs("2 offenders\na.cpp\nc.go", "3 offenders\na.cpp\nb.rs\nc.go")
    assert not _differs("2 offenders.\na.cpp\nc.go", "3 offenders.\na.cpp\nb.rs\nc.go")
    assert _differs("2 problems\na.cpp\nc.go", "3 offenders\na.cpp\nb.rs\nc.go")


def test_a_larger_number_in_the_headline_is_a_different_failure():
    assert _differs("shard 2 failed\na.cpp", "shard 1 failed\na.cpp\nb.rs")
    assert _differs("4 offenders\na.cpp", "3 offenders\na.cpp\nb.rs")


def test_a_blank_failure_text_is_different_and_never_raises():
    assert _differs("\n")
    assert _differs("  \n \n")


def test_a_huge_number_in_the_headline_never_raises():
    assert _differs("9" * 5000 + " offenders\na.cpp", "2 offenders\na.cpp\nb.rs")
    assert _differs("1" + "0" * 4999 + " x\na.cpp", "9" * 5000 + " x\na.cpp\nb.rs")


def test_a_literal_hash_in_a_headline_is_not_read_as_a_number_and_never_raises():
    assert _differs("shard # failed\na.cpp", "shard 1 failed\na.cpp\nb.rs")


def test_non_ascii_digits_are_not_counts_and_a_hash_never_collides_with_one():
    base = "٢ offenders\na.cpp\nb.rs"
    assert _differs("9 offenders\na.cpp", base)
    assert _differs("2 shard #\na.cpp", "# shard 2\na.cpp\nb.rs")


def test_a_changed_code_in_the_headline_is_not_a_count():
    """B-baseline-subset-code-shrinks: E404 -> E400 is another failure, not one offender fewer."""
    assert _differs("E400 request failed\n/a", "E404 request failed\n/a\n/b")
    assert _differs("2 of 9 failed\na.cpp\nc.go", "3 of 8 failed\na.cpp\nb.rs\nc.go")
    assert not _differs("2 of 9 failed\na.cpp\nc.go", "3 of 9 failed\na.cpp\nb.rs\nc.go")


def test_a_changed_identifier_is_different_when_the_detail_count_also_shrinks():
    assert _differs("E400 request failed\na", "E403 request failed\na\nb\nc\nd")
    assert _differs("shard 1 failed\na", "shard 4 failed\na\nb\nc\nd")


def test_an_error_code_before_a_count_label_is_still_an_identifier():
    for prefix in ("E-", "status=", "HTTP ", ""):
        assert _differs(f"{prefix}400 error\na", f"{prefix}403 error\na\nb\nc\nd"), prefix
    assert _differs("E-400 errors\na", "E-403 errors\na\nb\nc\nd")


def test_padding_on_a_count_or_total_does_not_change_the_failure():
    assert not _differs("2 of 9 failed\na\nc", "03 of 09 failed\na\nb\nc")
    assert not _differs("02 of 9 failed\na\nc", "2 of 09 failed\na\nc")
    assert _differs("2 of 8 failed\na\nc", "03 of 09 failed\na\nb\nc")


def test_base_comparison_reads_the_projects_count_patterns(tmp_path, monkeypatch):
    test_id = "tests/test_example.py::test_ratchet"
    recorded = {test_id: "unexpected rows: 3\na\nb\nc"}
    before = {test_id: "unexpected rows: 2\na\nc"}
    monkeypatch.setattr(BR.W, "rev", lambda *_: "base")
    monkeypatch.setattr(
        BR, "cache_snapshot", lambda *_: ({test_id: True}, recorded, {test_id: BL.SIG_WHOLE})
    )
    monkeypatch.delenv("DDFLOW_BASELINE_COUNT_PATTERNS", raising=False)

    def already_measured(*_args):
        raise AssertionError("cached failure text is enough to compare")

    gate = SimpleNamespace(command="pytest")
    assert not BR.on_base(tmp_path, "main", gate, [test_id], already_measured, before=before)["red"]
    config = tmp_path / ".ddflow" / "config.toml"
    config.parent.mkdir()
    config.write_text('[baseline]\ncount_patterns = ["unexpected rows: {count}"]\n')
    assert BR.on_base(tmp_path, "main", gate, [test_id], already_measured, before=before)["red"]


def test_a_headline_count_that_grows_is_different_even_with_repeated_details():
    assert _differs("3 offenders\na\na\na", "2 offenders\na\nb")


# B139a31c008: pytest's short summary carries the failure as ONE line, ``assert not [...]``, a
# repr of the offender list; a strict subset of the base's offenders is an improvement too.
_A = "ddflow/services/leases/recovery.py is 31757 bytes, over the 30000 limit: split it into a package"
_B = (
    "tests/test_recovery_safe_pass.py is 35458 bytes, over the 30000 limit: split it into a package"
)
_C = "ddflow/services/gates/other.py is 30500 bytes, over the 30000 limit: split it into a package"
_REPR_BASE = f"assert not ['{_A}', '{_B}', '{_C}']"


def test_a_repr_list_that_is_a_strict_subset_of_the_base_list_is_not_new():
    assert not _differs(f"assert not ['{_A}', '{_B}']", _REPR_BASE)
    assert not _differs(f"assert not ['{_C}']", _REPR_BASE)


def test_a_repr_list_with_an_added_or_replaced_item_is_still_new():
    assert _differs(f"assert not ['{_A}', 'new.py is 40000 bytes']", _REPR_BASE)
    assert _differs(f"assert not ['{_A}', '{_B}', '{_C}', 'new.py is 1 bytes']", _REPR_BASE)
    assert _differs(f"assert not ['{_A.replace('31757', '31758')}']", _REPR_BASE)


def test_a_repr_list_with_another_head_tail_or_an_empty_list_is_still_different():
    assert _differs(f"assert ['{_A}']", _REPR_BASE)
    assert _differs(f"assert not ['{_A}'] and x", _REPR_BASE)
    assert _differs("assert not []", _REPR_BASE)


def test_an_unparseable_or_cut_repr_list_stays_conservative():
    cut = f"assert not ['{_A}', '{_B[:20]}...{_B[-10:]}"
    assert _differs(f"assert not ['{_A}']", cut)  # no closing bracket: unread
    assert _differs(cut, _REPR_BASE)


def test_a_base_list_past_the_repr_length_limit_still_proves_a_subset():
    """reprlib shows six items then a bare ``...``; the branch's items among them are proven."""
    ids = [f"tests/t{i}.py is 3{i}000 bytes" for i in range(9)]
    shown = ", ".join(f"'{i}'" for i in ids[:6])
    base = f"assert not [{shown}, ...]"
    assert not _differs(f"assert not ['{ids[0]}', '{ids[3]}']", base)
    assert _differs(f"assert not ['{ids[0]}', '{ids[8]}']", base)  # hidden: unproven
    assert _differs(base, f"assert not ['{ids[0]}']")
    assert _differs(f"assert not ['{ids[0]}', ...]", base)  # the branch hides items


def test_a_list_cut_in_the_middle_by_pytest_is_never_read_as_a_subset():
    cut = f"assert not ['{_A}', 'tests/test_rec...: split it into a package', '{_C}']"
    assert not _differs(f"assert not ['{_A}']", cut)  # proven: it stands in the shown part
    assert _differs(f"assert not ['{_A}', '{_B}']", cut)  # _B is not shown whole: unproven
    assert _differs(cut, _REPR_BASE)
    assert _differs("assert not ['tests/x.py::te...st']", "assert not ['tests/x.py::te...st', 'b']")


def test_a_repeated_item_is_not_a_subset_of_the_base_list():
    assert _differs("assert not ['a', 'b', 'a']", "assert not ['a', 'b', 'c']")
    assert _differs("assert not ['a', 'a', 'b']", "assert not ['a', 'b', ...]")


def test_an_item_that_only_looks_like_an_element_inside_another_item_is_not_proof():
    assert _differs("assert not ['a']", "assert not [\", 'a', \", ...]")
    assert not _differs("assert not ['a']", "assert not ['a', 'b', ...]")
    assert _differs("assert not ['b']", "assert not ['a', 'te...st', 'b']")  # past the cut: unread


def test_a_repeat_of_an_offender_beyond_the_base_count_is_new():
    assert _differs("assert not ['a', 'a', 'b']", "assert not ['a', 'b']")
    assert not _differs("assert not ['a', 'b']", "assert not ['a', 'a', 'b']")


def test_a_malformed_cut_list_with_a_stray_separator_is_not_proof():
    assert _differs("assert not ['a']", "assert not [, 'a', ...]")
    assert _differs("assert not ['b']", "assert not ['a''b', ...]")


def test_a_bare_list_without_a_headline_stays_different():
    assert _differs("['a']", "['a', 'b']")
    assert not _differs("assert not ['a']", "assert not ['a', 'b']")


def test_adjacent_literals_and_stray_commas_are_not_list_elements():
    assert _differs("assert not ['a']", "assert not ['a' 'b']")  # one element 'ab'
    assert _differs("assert not ['a']", "assert not ['a',, 'b']")
    assert _differs("assert not ['a']", "assert not ['a', 'b',]")


def test_the_first_item_before_a_cut_one_is_a_whole_element():
    """pytest keeps the head of a cut repr verbatim, so ``'a'`` ahead of ``'b...c'`` is real."""
    assert not _differs("assert not ['a']", "assert not ['a', 'b...c']")
    assert _differs("assert not ['b']", "assert not ['a', 'b...c']")


def test_a_list_line_among_detail_lines_is_never_a_subset_of_another_list_line():
    """Lines would be matched without consuming the base's: a retained list also justifying a
    shrunk one hides a repeated offender."""
    base = "4 offenders\nassert not ['a', 'b']\nassert not ['c', 'd']"
    assert _differs("3 offenders\nassert not ['a']\nassert not ['a', 'b']", base)
    assert _differs("2 offenders\nassert not ['a', 'b']", "3 offenders\nassert not ['a', 'b', 'c']")


def test_adjacent_literals_in_a_cut_base_are_one_element():
    assert _differs("assert not ['a']", "assert not ['a' 'b', ...]")
    assert not _differs("assert not ['a']", "assert not ['a', 'b' 'c', ...]")
