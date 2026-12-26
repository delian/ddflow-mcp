"""B-pinsregen-premerge-code: a merge where both sides changed one generated table kept the
branch's whole table, so main's new rows were gone, with exit 0 and no word about it. In a
linked worktree nothing re-records the table afterwards."""

from __future__ import annotations

import re

import pytest

from ddflow.core.digest import content_digest
from ddflow.services import pins_text as T

BASE = {"a.one": "1", "b.two": "2", "c.three": "3"}


def _page(rows: dict[str, str], said: str = "Prose.") -> str:
    """A page as the knobs recipe writes one: a stated count, and a stamped table."""
    body = f"All {len(rows)} knobs\n\n| Knob | Default |\n|---|---|\n"
    body += "".join(f"| `{k}` | `{v}` |\n" for k, v in sorted(rows.items()))
    sha = content_digest(body.rstrip("\n"), length=12)
    return (
        f"{said}\n{len(rows)} knobs, listed here.\n\n<!-- ddflow:begin README/knobs sha={sha} -->\n"
        f"{body}<!-- ddflow:end README/knobs -->\nAfter.\n"
    )


def _merged(ours: dict, theirs: dict, base: dict | None = None) -> tuple[str, bool]:
    three = (ours, BASE if base is None else base, theirs)
    out, conflicted = T.merge_pin_text(*(_page(r).encode() for r in three))
    return out.decode(), conflicted


@pytest.mark.parametrize(
    ("ours", "theirs"),
    [
        ({"a.new": "x"}, {"c.new": "y"}),  # far apart
        ({"b.x": "x"}, {"b.y": "y"}),  # at the same place: git calls it a conflict
        ({"b.y": "x"}, {"b.x": "y"}),  # there too, theirs first
        ({"a.new": "x", "z": "9"}, {"a.other": "y", "zz": "8"}),
        ({"b.x": "x"}, {"b.x": "x"}),  # the same row on both sides
    ],
)
def test_rows_added_on_both_sides_are_all_there(ours, theirs):
    """And the page is what the recipe would write: count, order and stamp included."""
    out, conflicted = _merged(BASE | ours, BASE | theirs)
    assert not conflicted
    assert out == _page(BASE | ours | theirs)


def test_a_row_one_side_dropped_stays_dropped():
    ours = {k: v for k, v in BASE.items() if k != "a.one"} | {"b.x": "x"}
    out, _ = _merged(ours, BASE | {"b.y": "y"})
    assert out == _page(ours | {"b.y": "y"})
    out, _ = _merged(BASE | {"b.x": "x"}, {k: v for k, v in BASE.items() if k != "b.two"})
    assert "`b.two`" not in out and "`b.x`" in out


def test_a_row_only_they_changed_takes_their_value_and_one_both_changed_keeps_ours():
    out, conflicted = _merged(BASE | {"b.two": "ours"}, BASE | {"b.two": "theirs", "b.y": "y"})
    assert "| `b.two` | `ours` |" in out and "`theirs`" not in out and "`b.y`" in out
    assert not conflicted
    out, _ = _merged(BASE | {"b.x": "x"}, BASE | {"b.two": "theirs"})
    assert "| `b.two` | `theirs` |" in out and "`b.x`" in out


def test_a_table_only_one_side_changed_is_taken_whole():
    assert _merged(BASE, BASE | {"n": "1"})[0] == _page(BASE | {"n": "1"})
    assert _merged(BASE | {"n": "1"}, BASE)[0] == _page(BASE | {"n": "1"})


def test_no_marker_of_a_conflict_is_left_in_a_generated_table():
    out, _ = _merged(BASE | {"b.x": "x", "b.two": "o"}, BASE | {"b.y": "y", "b.two": "t"})
    assert not re.search(r"^(<{7}|\|{7}|={7}|>{7})", out, re.M)


def test_prose_both_sides_edited_is_still_a_conflict():
    three = (
        _page(BASE | {"b.x": "x"}, "Ours."),
        _page(BASE),
        _page(BASE | {"b.y": "y"}, "Theirs."),
    )
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    assert conflicted and b"Ours." in out and b"Theirs." in out
    assert b"`b.x`" in out and b"`b.y`" in out


def test_a_block_on_one_line_is_kept_as_ours_and_breaks_nothing():
    one = "<!-- ddflow:begin N sha=0 -->{}<!-- ddflow:end N -->\n"
    three = (one.format(x).encode() for x in ("ours", "base", "theirs"))
    assert T.merge_pin_text(*three) == (one.format("ours").encode(), False)


def test_a_count_of_something_else_is_left_alone():
    """The same number, in prose neither side touched and in another block."""
    other = "<!-- ddflow:begin README/other sha=0 -->\n4 knobs elsewhere\n<!-- ddflow:end README/other -->\n"
    tail = f"Setting 4 knobs is enough.\n{other}"
    pages = (BASE | {"b.x": "x"}, BASE, BASE | {"b.y": "y"})
    out, _ = T.merge_pin_text(*((_page(r) + tail).encode() for r in pages))
    assert out.decode() == _page(BASE | {"b.x": "x", "b.y": "y"}) + tail


def test_a_table_without_code_marks_is_counted_too():
    def page(*names: str) -> bytes:
        rows = "".join(f"| {n} | 1 |\n" for n in names)
        body = f"All {len(names)} tools\n\n| Tool | N |\n|---|:-:|\n{rows}"
        sha = content_digest(body.rstrip("\n"), length=12)
        return f"<!-- ddflow:begin T sha={sha} -->\n{body}<!-- ddflow:end T -->\n".encode()

    assert T.merge_pin_text(page("a", "b", "z"), page("a", "z"), page("a", "c", "z")) == (
        page("a", "b", "c", "z"),
        False,
    )
