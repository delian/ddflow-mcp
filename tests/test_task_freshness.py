"""Task freshness (RR-freshness): how far the code moved from what a task describes.

The pure parts: the stamp, the last-reviewed time, the items a description names that finished,
and the text with its three ways to settle a drifted task. The claim end to end is
`tests/test_task_freshness_claim.py`."""

from __future__ import annotations

from types import SimpleNamespace

from ddflow.services import drift as D
from ddflow.services import freshness as FR


def ev(subject, kind, ts, **data):
    return SimpleNamespace(subject=subject, kind=kind, ts=ts, data=data)


def drifted(**kw):
    base = {"item": "T", "base": "main", "since": "abc", "how": "filed", "tip": "f" * 40,
            "touching": 3, "files": ("a.py", "b.py"), "commits": 5}  # fmt: skip
    return FR.Freshness(**{**base, **kw})


def test_the_stamp_is_the_newest_fresh_tag_and_other_tags_are_ignored():
    assert FR.stamp_of(["wave:2", "fresh:aaa", "x", "fresh:bbb "]) == "bbb"
    assert FR.stamp_of(["wave:2", "fresh"]) == ""


def test_reviewed_at_is_the_last_body_or_globs_edit_else_the_filing():
    events = [
        ev("T", "task.updated", "2026-03-01T00:00:00Z", priority=5),  # not a description edit
        ev("T", "task.updated", "2026-02-01T00:00:00Z", body="x"),
        ev("U", "task.updated", "2026-04-01T00:00:00Z", body="other item"),
        ev("T", "task.updated", "2026-02-15T00:00:00Z", globs=["a.py"]),
        ev("T", "task.added", "2026-05-01T00:00:00Z", body="not an update"),
    ]
    assert FR.reviewed_at("2026-01-01T00:00:00Z", events, "T") == (
        "2026-02-15T00:00:00Z",
        "edit",
        "",
    )
    assert FR.reviewed_at("2026-01-01T00:00:00Z", [], "T") == ("2026-01-01T00:00:00Z", "filed", "")


def test_a_fresh_tag_and_a_later_body_edit_each_win_by_their_own_time():
    tagged = ev("T", "task.updated", "2026-02-01T00:00:00Z", tags=["x", "fresh:aaa"])
    edited = ev("T", "task.updated", "2026-03-01T00:00:00Z", body="rewritten")
    same = ev("T", "task.updated", "2026-04-01T00:00:00Z", tags=["x", "fresh:aaa"], priority=2)
    assert FR.reviewed_at("2026-01-01T00:00:00Z", [tagged], "T") == (
        "2026-02-01T00:00:00Z",
        "tag",
        "aaa",
    )
    assert FR.reviewed_at("2026-01-01T00:00:00Z", [tagged, edited], "T")[1:] == ("edit", "")
    # re-sending the same stamp is not a new review
    assert FR.reviewed_at("2026-01-01T00:00:00Z", [tagged, edited, same], "T")[1:] == ("edit", "")
    newer = ev("T", "task.updated", "2026-05-01T00:00:00Z", tags=["fresh:aaa", "fresh:bbb"])
    assert FR.reviewed_at("2026-01-01T00:00:00Z", [tagged, edited, newer], "T")[1:] == (
        "tag",
        "bbb",
    )


def test_a_description_naming_an_item_that_finished_since_is_listed():
    done = SimpleNamespace(state="done", completed_at="2026-03-01T00:00:00Z", removed=False)
    early = SimpleNamespace(state="done", completed_at="2026-01-01T00:00:00Z", removed=False)
    open_ = SimpleNamespace(state="open", completed_at="", removed=False)
    state = SimpleNamespace(items={"DX-new": done, "DX-old": early, "DX-open": open_})
    body = "Builds on DX-new and DX-old, waits for DX-open; not DX-missing."
    assert FR.named_finished(body, state, "T", "2026-02-01T00:00:00Z") == ("DX-new",)
    assert FR.named_finished(body, state, "DX-new", "2026-02-01T00:00:00Z") == ()  # never itself


def test_a_task_that_did_not_drift_says_nothing_whatever_the_knobs():
    assert FR.text_of(FR.Freshness("T", "main", "abc", "filed"), warn=1, block=1) == ("", "")


def test_the_levels_follow_the_two_thresholds_and_zero_is_off():
    f = drifted()
    assert FR.text_of(f, warn=5, block=0)[0] == ""  # 3 commits under warn 5
    assert FR.text_of(f, warn=3, block=0)[0] == "warn"
    assert FR.text_of(f, warn=3, block=3)[0] == "block"  # block wins at its own threshold
    assert FR.text_of(f, warn=0, block=0)[0] == ""
    only_decision = drifted(touching=0, files=(), decisions=("D-x (added)",))
    assert (
        FR.text_of(only_decision, warn=5, block=0)[0] == "warn"
    )  # a changed decision always speaks


def test_the_text_names_what_moved_and_the_three_ways_to_settle_the_task():
    f = drifted(
        files=tuple(f"f{i}.py" for i in range(6)), decisions=("D-x (added)",),
        moved=(("old.py", "new.py"), ("gone.py", "deleted")), finished=("DX-new",),
    )  # fmt: skip
    level, text = FR.text_of(f, warn=1, block=0)
    assert level == "warn" and text.startswith(
        "T has DRIFTED since it was filed: 3 commits on main touched your files"
    )
    assert "(f0.py, f1.py, f2.py, f3.py +2)" in text and "decisions changed: D-x (added)" in text
    assert (
        "old.py -> new.py, gone.py -> deleted" in text
        and "finished since it was written: DX-new" in text
    )
    assert "REVISED (edit its body), OBSOLETE (abandon it)" in text
    assert f"ddflow update T --add-tags fresh:{'f' * 12}`" in text
    assert "last reviewed" in FR.text_of(drifted(how="tag"), warn=1, block=0)[1]


def test_a_long_list_of_decisions_moves_and_finished_items_is_cut_and_counted():
    """Hundreds of decisions can govern one glob: the paragraph rides the brief and the claim, so
    every list in it names a few and counts the rest."""
    f = drifted(
        decisions=tuple(f"D{i:03d} (added)" for i in range(300)),
        moved=tuple((f"o{i}.py", f"n{i}.py") for i in range(20)),
        finished=tuple(f"DX-{i}" for i in range(50)),
    )
    text = FR.text_of(f, warn=1, block=0)[1]
    assert "decisions changed: D000 (added), D001 (added), D002 (added), D003 (added) +296" in text
    assert "o3.py -> n3.py +16" in text and "o4.py" not in text
    assert "DX-3 +46" in text and "DX-4," not in text
    assert len(text) < 1200


def test_drift_core_helpers_exist_for_the_window_and_the_stamp(tmp_path):
    assert D.sha_before(tmp_path, "main", "2026-01-01T00:00:00Z") == ""  # not a git tree: unknown
    assert D.commits_touching(tmp_path, "abc", "main", ["a.py"]) is None


def test_events_in_any_order_give_the_same_review_point():
    """Review finding: the answer depended on the order the events arrived in."""
    tagged = ev("T", "task.updated", "2026-02-01T00:00:00Z", tags=["fresh:aaa"])
    edited = ev("T", "task.updated", "2026-03-01T00:00:00Z", body="rewritten", tags=["fresh:aaa"])
    forward = FR.reviewed_at("2026-01-01T00:00:00Z", [tagged, edited], "T")
    assert forward == FR.reviewed_at("2026-01-01T00:00:00Z", [edited, tagged], "T")
    assert forward[1:] == ("edit", "")


def test_an_empty_stamp_is_unknown_never_head_to_base(tmp_path):
    """Review finding: `..base` means HEAD..base, which looked like a genuinely fresh task."""
    import subprocess

    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    assert D.commits_touching(tmp_path, "", "main", ["a.py"]) is None


def test_the_head_line_says_stamped_for_a_tag_whose_event_is_not_in_the_log():
    assert "since it was stamped" in FR.text_of(drifted(how="stamp"), warn=1, block=0)[1]
    assert "since it was last reviewed" in FR.text_of(drifted(how="edit"), warn=1, block=0)[1]
