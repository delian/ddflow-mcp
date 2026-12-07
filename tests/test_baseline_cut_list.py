"""Bug B17ded97c5f: pytest CUT the list repr of an improving ratchet test, so the recorded
reason (``assert not ['a', 'b...``) proves nothing. The whole offender lines pytest printed in the
failure section are kept (`failed_details`) and compared instead, as a multiset."""

from __future__ import annotations

from ddflow.services import flakes as F
from ddflow.services.gates import baseline_red as BR
from ddflow.services.testrunner import pytest_details as PD

TID = "tests/test_ratchet.py::test_no_new_oversized_file"


def _out(offenders: list[str], summary: str | None = None) -> str:
    lines = "\n".join(f"E         {o}" for o in offenders)
    whole = "', '".join(offenders)
    cut = "E       assert not ['" + whole[:40] + "..." + whole[-20:] + "']"
    reason = summary or ("assert not ['" + whole[:40] + "..." + whole[-20:] + "']")
    return (
        "=== FAILURES ===\n"
        "___ test_no_new_oversized_file ___\n\n"
        ">       assert not bad, 'r-small-files:\\n' + '\\n'.join(bad)\n"
        f"E       AssertionError: r-small-files:\n{lines}\n{cut}\n\n"
        "tests/test_ratchet.py:28: AssertionError\n"
        "=== short test summary info ===\n"
        f"FAILED {TID} - {reason}\n1 failed in 1s\n"
    )


def _differs_ev(branch: list[str], base: list[str]) -> bool:
    b, m = F.failure_evidence(_out(branch)), F.failure_evidence(_out(base))
    return BR._differs(TID, BR._failure_sigs(b), BR._base_signatures(m, [TID]))


MAIN = [f"pkg/m{i}.cpp is {900 + i} bytes" for i in range(12)]


def test_the_whole_offender_lines_are_kept_when_the_reason_was_cut():
    ev = F.failure_evidence(_out(MAIN))
    assert ev["failed_details"][TID][0] == "AssertionError: r-small-files:"
    assert ev["failed_details"][TID][1:13] == MAIN
    assert "..." in ev["failed_reasons"][TID]


def test_a_cut_branch_list_that_is_a_strict_subset_of_the_base_is_not_new():
    assert not _differs_ev(MAIN[:10], MAIN)


def test_the_same_cut_list_is_not_new():
    assert not _differs_ev(MAIN, MAIN)


def test_an_added_or_replaced_offender_is_new():
    assert _differs_ev([*MAIN[:10], "pkg/new.cpp is 999 bytes"], MAIN)
    assert _differs_ev([*MAIN[:9], "pkg/new.cpp is 999 bytes"], MAIN)


def test_a_repeated_offender_does_not_hide_behind_the_base_line():
    assert _differs_ev([*MAIN[:3], MAIN[0]], MAIN)


def test_a_list_with_no_whole_lines_stays_different():
    """No E-lines beyond the cut repr: nothing proves a subset."""
    out = (
        "=== FAILURES ===\n___ test_x ___\nE       assert not ['aaaa', 'bbb...ccc']\n"
        "=== short test summary info ===\nFAILED t.py::test_x - assert not ['aaaa', 'bbb...\n"
    )
    ev = F.failure_evidence(out)
    base = F.failure_evidence(out.replace("aaaa", "zzzz"))
    assert BR._differs(
        "t.py::test_x", BR._failure_sigs(ev), BR._base_signatures(base, ["t.py::test_x"])
    )


def test_details_past_the_cap_are_not_kept_and_stay_different():
    many = [f"pkg/m{i}.cpp is {i} bytes" for i in range(PD.DETAIL_LINES + 5)]
    assert "failed_details" not in F.failure_evidence(_out(many))
    assert _differs_ev(many[:10], many)


def test_an_unknown_format_without_details_stays_different():
    assert BR._differs(TID, {TID: "boom 1..."}, {TID: "boom 2..."})


def test_captured_output_is_not_assertion_message():
    out = _out(MAIN).replace(
        "tests/test_ratchet.py:28: AssertionError\n",
        "tests/test_ratchet.py:28: AssertionError\n----- Captured stdout call -----\nE   noise 1\n",
    )
    other = out.replace("noise 1", "noise 2")
    a, b = F.failure_evidence(out), F.failure_evidence(other)
    assert a["failed_details"] == b["failed_details"]
    assert "E   noise" not in str(a["failed_details"])
    assert not BR._differs(TID, BR._failure_sigs(a), BR._base_signatures(b, [TID]))


def test_an_echo_with_unquoted_or_unprinted_items_stays_and_substrings_prove_nothing():
    head = "AssertionError: r:"
    assert _sig([head, "old", "assert not [1, ...]"])[-1] == "assert not [1, ...]"
    assert _sig([head, "aa", "assert not ['a', ...]"])[-1] == "assert not ['a', ...]"


def test_a_short_section_header_closes_the_previous_section():
    out = _out(MAIN).replace(
        "=== short test summary info ===",
        "_ test_other_with_a_long_name _\nE       stray line\n=== short test summary info ===",
    )
    assert "stray line" not in str(F.failure_evidence(out)["failed_details"])


def _sig(details, reason="assert not ['a...") -> list[str]:
    from ddflow.services.gates.baseline_sig import failure_sig

    return failure_sig(
        {"failed_reasons": {TID: reason}, "failed_details": {TID: details}}, TID
    ).splitlines()


def test_an_echo_of_the_container_is_dropped_only_when_the_lines_already_say_its_items():
    head = "AssertionError: r:"
    assert _sig([head, "a", "b", "assert not ['a', 'b']"]) == [
        head,
        "a",
        "b",
    ]
    # a `+  where` echo after it goes too
    assert _sig([head, "a", "assert not ['a', ...]", "+  where ['a', ...] = f()"]) == [
        head,
        "a",
    ]


def test_a_repr_holding_an_item_no_line_prints_is_evidence_and_stays():
    head = "AssertionError: r:"
    assert _sig([head, "old", "assert not ['new']"])[-1] == "assert not ['new']"
    base = _sig([head, "old", "assert not ['a', 'b', 'c']"])
    branch = _sig([head, "old", "assert not ['x', 'y']"])
    assert base != branch


def test_a_narrow_capture_header_closes_the_section():
    out = _out(MAIN).replace(
        "tests/test_ratchet.py:28: AssertionError\n",
        "tests/test_ratchet.py:28: AssertionError\n- Captured stdout call -\nE   noise\n",
    )
    assert "noise" not in str(F.failure_evidence(out)["failed_details"])


def test_a_parameter_id_with_a_double_colon_finds_its_section():
    pid = "t.py::test_r[a::b]"
    out = "=== FAILURES ===\n___ test_r[a::b] ___\nE   head\nE   line 1\n=== short test summary info ===\n"
    assert PD.failure_details(out, {pid: "assert not [x..."}) == {pid: ["head", "line 1"]}


def test_a_path_with_brackets_and_a_non_container_assert_line():
    from ddflow.services.gates.baseline_sig import failure_sig

    pid = "tests/[legacy]/t.py::test_x"
    out = (
        "=== FAILURES ===\n___ test_x ___\nE   head\nE   line 1\n=== short test summary info ===\n"
    )
    assert PD.failure_details(out, {pid: "assert not [x..."}) == {pid: ["head", "line 1"]}
    ev = {
        "failed_reasons": {TID: "assert a == b ..."},
        "failed_details": {TID: ["AssertionError: c", "kept", "assert a == b"]},
    }
    assert failure_sig(ev, TID).splitlines() == ["AssertionError: c", "kept", "assert a == b"]


def test_an_echo_with_a_mixed_unquoted_item_stays():
    head = "AssertionError: r:"
    assert _sig([head, "a", "assert not [1, 'a']"])[-1] == "assert not [1, 'a']"
    assert _sig([head, "a", "assert not ['a', 2, ...]"])[-1] == "assert not ['a', 2, ...]"
    assert _sig([head, "a", "assert not ['a', ...]"]) == [head, "a"]


def test_a_cached_one_line_cut_text_is_measured_again_against_a_detail_backed_branch():
    assert BR._stale_cut("head\nline", "assert not ['a...")
    assert not BR._stale_cut("head\nline", "head\nline")
    assert not BR._stale_cut("assert not ['b...", "assert not ['a...")
    assert not BR._stale_cut(None, "assert not ['a...")


def test_empty_items_and_dotted_words_prove_nothing_and_a_complete_reason_is_not_stale():
    head = "AssertionError: r:"
    assert _sig([head, "'x' is big", "assert not ['']"])[-1] == "assert not ['']"
    assert _sig([head, "unexpected foo.py", "assert not ['foo', 'foo.py']"])[-1].startswith(
        "assert"
    )
    assert not BR._stale_cut("head\nline", "AssertionError: waiting for '...'")
    assert not BR._stale_cut("head\nline", "boom")


def test_a_path_segment_or_a_word_inside_a_longer_line_proves_nothing():
    head = "AssertionError: r:"
    assert _sig([head, "unexpected /foo/bar", "assert not ['foo']"])[-1] == "assert not ['foo']"
    assert _sig([head, "unexpected /foo/bar", "assert not ['bar']"])[-1] == "assert not ['bar']"


def test_a_singleton_tuple_echo_goes_and_a_comparison_after_the_container_stays():
    head = "AssertionError: r:"
    assert _sig([head, "a", "assert not ('a',)"]) == [head, "a"]
    assert (
        _sig([head, "a", "assert not ['a'] == ['c', 'd']"])[-1] == "assert not ['a'] == ['c', 'd']"
    )


def test_a_repeated_item_needs_a_printed_line_per_repeat():
    head = "AssertionError: r:"
    assert _sig([head, "a", "assert not ['a']"]) == [head, "a"]
    assert _sig([head, "a", "assert not ['a', 'a']"])[-1] == "assert not ['a', 'a']"


def test_the_first_message_line_is_proven_past_the_exception_name():
    assert _sig(["AssertionError: a", "b", "assert not ['a', 'b']"]) == ["AssertionError: a", "b"]


def _whole_branch(offenders: list[str]) -> dict:
    """What a branch whose container repr pytest did NOT cut keeps: one whole reason line, no details."""
    return {TID: "assert not [" + ", ".join(repr(o) for o in offenders) + "]"}


def test_a_whole_one_line_repr_that_is_a_subset_of_a_detail_backed_base_is_not_new():
    """Bf0de4d1bd9 (and its duplicate Bb9478b6878): the improved branch is short enough for pytest
    to print the list whole, the base was cut and is read from its detail lines."""
    base = BR._base_signatures(F.failure_evidence(_out(MAIN)), [TID])
    assert not BR._differs(TID, _whole_branch(MAIN[:3]), base)
    assert not BR._differs(TID, _whole_branch(MAIN), base)


def test_a_whole_one_line_repr_with_a_new_or_repeated_offender_is_new():
    base = BR._base_signatures(F.failure_evidence(_out(MAIN)), [TID])
    assert BR._differs(TID, _whole_branch([*MAIN[:2], "pkg/new.cpp is 999 bytes"]), base)
    assert BR._differs(TID, _whole_branch([MAIN[0], MAIN[0]]), base)
    assert BR._differs(TID, {TID: "assert not ['" + MAIN[0] + "', 3]"}, base)
    assert BR._differs(TID, {TID: "assert not []"}, base)


def test_a_whole_repr_compares_with_tree_paths_and_addresses_blanked():
    """Roborev job 7038: the branch and the base scratch tree print different roots."""
    here, there = "/home/u/.ddflow/worktrees/item", "/tmp/ddflow-base.abcd1234"
    base = {TID: f"AssertionError: r:\n{there}/pkg/a.cpp is 9 bytes\n{there}/pkg/b.cpp is 8 bytes"}
    mine = {TID: f"assert not ['{here}/pkg/a.cpp is 9 bytes']"}
    assert not BR._differs(TID, mine, base)
    assert BR._differs(TID, {TID: f"assert not ['{here}/pkg/c.cpp is 9 bytes']"}, base)


def test_a_changed_offender_line_is_new_on_the_whole_repr_path_as_on_the_multiline_one():
    """Count tolerance applies to a headline only; a shrunk offender line is a different one."""
    base = {TID: "AssertionError: r:\npkg/a.cpp is 1000 bytes\npkg/b.cpp is 2000 bytes"}
    shrunk = {TID: "AssertionError: r:\npkg/a.cpp is 900 bytes\npkg/b.cpp is 2000 bytes"}
    assert BR._differs(TID, shrunk, base)
    assert BR._differs(
        TID, {TID: "assert not ['pkg/a.cpp is 900 bytes', 'pkg/b.cpp is 2000 bytes']"}, base
    )


def test_a_whole_repr_holding_an_ellipsis_is_never_read_as_whole():
    """pytest's own cut sits inside an item and looks the same, so it proves nothing."""
    base = {TID: "AssertionError: r:\npkg/a...b.cpp is 9 bytes\npkg/c.cpp is 9 bytes"}
    assert BR._differs(TID, {TID: "assert not ['pkg/a...b.cpp is 9 bytes']"}, base)


# B199ddfcd37: a cached one-line cut text the base could not detail is measured once, not on every run.
import json  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from ddflow.services.gates import baseline as BL  # noqa: E402

_CUT = "assert not ['pkg/a.cpp is 9 bytes', 'pkg/b.c..."
_BRANCH = {TID: "AssertionError: r:\npkg/a.cpp is 9 bytes"}


def _remeasures(tmp_path, monkeypatch, stamped: bool) -> bool:
    monkeypatch.setattr(BR.W, "rev", lambda *_: "base")
    gate = SimpleNamespace(command="pytest")
    if stamped:  # what the current code writes after it measured the base
        BL.cache_store(tmp_path, "base", {TID: True}, 3600, gate.command, {TID: _CUT})
    else:  # an entry the older code wrote: whole marker, no generation
        path = BL._path(tmp_path, "base", gate.command)
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"sha": "base", "ids": {TID: [True, BL.CLOCK.wall(), _CUT, "whole"]}})
        )
    ran: list[int] = []
    monkeypatch.setattr(BR, "_run_chunks", lambda *_a, **_k: ran.append(1) or "not run")
    BR.on_base(tmp_path, "main", gate, [TID], None, ttl_s=3600, before=_BRANCH)
    return bool(ran)


def test_an_entry_measured_by_the_current_code_is_not_measured_again_for_a_stale_cut(
    tmp_path, monkeypatch
):
    assert not _remeasures(tmp_path, monkeypatch, stamped=True)


def test_an_entry_from_before_detail_extraction_is_still_measured_again(tmp_path, monkeypatch):
    assert _remeasures(tmp_path, monkeypatch, stamped=False)


def test_a_legacy_entry_is_measured_once_then_stamped_and_left_alone(tmp_path, monkeypatch):
    """Roborev 7065/review: the write side too: the measurement stores the marker, the next run skips."""
    monkeypatch.setattr(BR.W, "rev", lambda *_: "base")
    gate = SimpleNamespace(command="pytest")
    path = BL._path(tmp_path, "base", gate.command)
    path.parent.mkdir(parents=True)
    legacy = {TID: [True, BL.CLOCK.wall(), _CUT, "whole"]}
    path.write_text(json.dumps({"sha": "base", "ids": legacy}))
    ran: list[int] = []

    def measure(*_a, **_k):  # what the real `_run_chunks` does: measure, then `cache_store`
        ran.append(1)
        BL.cache_store(tmp_path, "base", {TID: True}, 3600, gate.command, {TID: _CUT})
        return "not run"

    monkeypatch.setattr(BR, "_run_chunks", measure)
    for _ in range(3):
        BR.on_base(tmp_path, "main", gate, [TID], None, ttl_s=3600, before=_BRANCH)
    assert len(ran) == 1
