"""B-pinsregen-premerge-code: a merge where both sides changed one generated table kept the
branch's whole table, so main's new rows were gone, with exit 0 and no word about it. In a
linked worktree nothing re-records the table afterwards."""

from __future__ import annotations

import random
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


@pytest.mark.parametrize(
    "page",
    [
        "<!-- ddflow:begin N sha=0 -->{}<!-- ddflow:end N -->\n",
        "<!-- ddflow:begin N sha=0 -->| `a` | {} |\n| `z` | 1 |\n<!-- ddflow:end N -->\n",
        "<!-- ddflow:begin N sha=0 -->\n| `a` | {} |\n| `z` | 1 |<!-- ddflow:end N -->\n",
    ],
    ids=["one line", "content after the begin marker", "content before the end marker"],
)
def test_a_block_whose_markers_share_a_line_is_kept_whole_as_ours(page):
    """No recipe writes one: which part is a row cannot be told, so nothing is half merged."""
    three = (page.format(x).encode() for x in ("ours", "base", "theirs"))
    assert T.merge_pin_text(*three) == (page.format("ours").encode(), False)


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


def test_a_table_that_is_gone_on_one_side_or_both_breaks_nothing():
    whole, bare = _page(BASE), "Prose.\n3 knobs, listed here.\n\nAfter.\n"
    grown = _page(BASE | {"n": "1"})

    def merged(*three: str) -> tuple[str, bool]:
        out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
        return out.decode(), conflicted

    assert merged(bare, whole, bare) == (bare, False)
    assert merged(bare, whole, whole) == (bare, False)
    assert merged(whole, whole, bare) == (bare, False)
    assert merged(whole, bare, bare) == (whole, False)  # new on our side
    assert merged(bare, bare, whole) == (whole, False)  # new on theirs
    assert "README/knobs" in merged(grown, bare, whole)[0]  # new on both, with no base to merge by


def test_any_mix_of_changes_gives_the_page_the_recipe_would_write():
    """Rows added, dropped and changed at random on either side: the exact page, count and stamp."""
    keys, rng = [f"k.{c}" for c in "abcdefgh"], random.Random(7)
    for _ in range(300):
        base = {k: "1" for k in keys if rng.random() < 0.6}
        ours, theirs = (
            {k: v for k, v in base.items() if rng.random() < 0.85}
            | {k: rng.choice("123") for k in keys if rng.random() < 0.25}
            for _side in range(2)
        )
        want = {}
        for k in keys:
            mine = ours.get(k)
            if (value := theirs.get(k) if mine == base.get(k) else mine) is not None:
                want[k] = value
        assert _merged(ours, theirs, base) == (_page(want), False), (ours, base, theirs)


def _tools(*rows: tuple[str, str, str]) -> str:
    """README/tools as `api/readme_tools.py` renders it: the first cell is the GROUP, shared by
    many rows, and the summary gives a count per tier beside the total."""
    core, std = (sum(t == tier for _, _, t in rows) for tier in ("core", "standard"))
    body = (
        f"<details><summary>All {len(rows)} MCP tools by their own name (the flat list): {core} in "
        f"the `core` tier, {std} more in `standard`, {len(rows) - core - std} more in `all`"
        "</summary>\n\n| Group | Tool | Tier | What it does |\n|---|---|---|---|\n"
    )
    body += "".join(f"| {g} | `{n}` | {t} | Does {n}. |\n" for g, n, t in rows) + "\n</details>"
    sha = content_digest(body, length=12)
    return (
        f"<!-- ddflow:begin README/tools sha={sha} -->\n{body}\n<!-- ddflow:end README/tools -->\n"
    )


A, B, Z = ("Queue", "next", "core"), ("Queue", "claim", "core"), ("Rules", "rule", "all")


@pytest.mark.parametrize(
    ("ours", "theirs", "want"),
    [
        (
            [A, ("Queue", "mine", "all"), B, Z],
            [A, B, Z, ("Rules", "yours", "standard")],
            [A, ("Queue", "mine", "all"), B, Z, ("Rules", "yours", "standard")],
        ),
        (  # in one group, at one place
            [A, B, ("Queue", "mine", "all"), Z],
            [A, B, ("Queue", "yours", "standard"), Z],
            [A, B, ("Queue", "mine", "all"), ("Queue", "yours", "standard"), Z],
        ),
    ],
)
def test_tools_of_one_group_are_not_taken_for_one_row(ours, theirs, want):
    out, conflicted = T.merge_pin_text(*(_tools(*r).encode() for r in (ours, [A, B, Z], theirs)))
    assert not conflicted
    assert out.decode() == _tools(*want)


@pytest.mark.parametrize(
    ("ours", "theirs", "want"),
    [
        (  # both move one tool, to different tiers: ours stays, and is what is counted
            [("Queue", "next", "standard"), B, Z],
            [("Queue", "next", "all"), B, Z],
            [("Queue", "next", "standard"), B, Z],
        ),
        (  # both add the same tool, and one more each
            [A, B, ("Queue", "same", "all"), ("Rules", "mine", "core"), Z],
            [A, B, ("Queue", "same", "all"), Z, ("Rules", "yours", "standard")],
            [
                A,
                B,
                ("Queue", "same", "all"),
                ("Rules", "mine", "core"),
                Z,
                ("Rules", "yours", "standard"),
            ],
        ),
        (
            [A, Z],
            [A, Z, ("Rules", "new", "core")],
            [A, Z, ("Rules", "new", "core")],
        ),  # both drop one
    ],
)
def test_the_totals_are_those_of_the_rows_that_are_there(ours, theirs, want):
    out, conflicted = T.merge_pin_text(*(_tools(*r).encode() for r in (ours, [A, B, Z], theirs)))
    assert (out.decode(), conflicted) == (_tools(*want), False)


def test_a_total_nothing_in_the_table_explains_stays_ours():
    def page(rows: int, note: int) -> bytes:
        body = f"{rows} tools, {note} of them slow\n\n| Tool | N |\n|---|---|\n"
        body += "".join(f"| `{'abcdefgh'[i]}` | 1 |\n" for i in range(rows))
        return f"<!-- ddflow:begin T sha=0 -->\n{body}<!-- ddflow:end T -->\n".encode()

    out, _ = T.merge_pin_text(page(4, 91), page(3, 90), page(5, 92))
    assert b"5 tools, 91 of them slow" in out


def test_a_new_section_counts_too():
    """README/knobs: `N knobs across M sections`, in the block and in the page's first lines."""

    def page(*keys: str) -> str:
        said = f"{len(keys)} knobs across {len({k.split('.')[0] for k in keys})} sections"
        body = f"All {said}\n\n| Knob | Default |\n|---|---|\n"
        body += "\n".join(f"| `{k}` | 1 |" for k in keys)
        sha = content_digest(body, length=12)
        mark = "<!-- ddflow:{} README/knobs{} -->"
        return f"{said}, documented.\n{mark.format('begin', f' sha={sha}')}\n{body}\n{mark.format('end', '')}\n"

    three = (page("a.x", "a.y", "z.z"), page("a.x", "z.z"), page("a.x", "m.n", "z.z"))
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    assert (out.decode(), conflicted) == (page("a.x", "a.y", "m.n", "z.z"), False)


@pytest.mark.parametrize(
    ("ours", "theirs", "want"),
    [
        (  # both add one tool, each under its own group
            [A, B, ("Queue", "same", "all"), Z],
            [A, B, ("Rules", "same", "all"), Z],
            [A, B, ("Queue", "same", "all"), Z],
        ),
        (  # both move one, to different groups
            [A, ("Rules", "claim", "core"), Z],
            [A, ("Other", "claim", "core"), Z],
            [A, ("Rules", "claim", "core"), Z],
        ),
    ],
)
def test_one_tool_is_one_row_whatever_group_it_is_in(ours, theirs, want):
    out, conflicted = T.merge_pin_text(*(_tools(*r).encode() for r in (ours, [A, B, Z], theirs)))
    assert (out.decode(), conflicted) == (_tools(*want), False)


def test_a_number_is_corrected_for_what_it_counts_not_for_what_it_equals():
    """Both sides add a row in one new section: rows and sections had the same numbers so far."""

    def page(*keys: str) -> bytes:
        body = f"All {len(keys)} knobs across {len({k[0] for k in keys})} sections\n\n"
        body += "| Knob | N |\n|---|---|\n" + "\n".join(f"| `{k}` | 1 |" for k in keys)
        sha = content_digest(body, length=12)
        return f"<!-- ddflow:begin T sha={sha} -->\n{body}\n<!-- ddflow:end T -->\n".encode()

    three = (page("a.x", "b.x", "c.m"), page("a.x", "b.x"), page("a.x", "b.x", "c.n"))
    assert T.merge_pin_text(*three) == (page("a.x", "b.x", "c.m", "c.n"), False)


def test_a_line_both_sides_reworded_is_there_once():
    def page(intro: str) -> bytes:
        return f"<!-- ddflow:begin T sha=0 -->\n{intro}\n<!-- ddflow:end T -->\n".encode()

    out, conflicted = T.merge_pin_text(page("Our words."), page("The words."), page("Their words."))
    assert not conflicted and b"Our words." in out and b"Their words." not in out


def test_the_tool_names_the_row_even_when_every_group_has_one():
    """The group column is unique by chance then: the marked name is still what the row is about."""
    base = [("Queue", "next", "core"), ("Rules", "rule", "all")]
    ours = [("Queue", "next", "standard"), ("Rules", "rule", "all")]
    theirs = [("Other", "next", "core"), ("Rules", "rule", "all")]
    out, conflicted = T.merge_pin_text(*(_tools(*r).encode() for r in (ours, base, theirs)))
    assert (out.decode(), conflicted) == (_tools(*ours), False)


def test_a_line_only_they_added_beside_one_we_reworded_is_kept():
    def page(*lines: str) -> bytes:
        body = "".join(f"{x}\n" for x in lines)
        return f"<!-- ddflow:begin T sha=0 -->\n{body}<!-- ddflow:end T -->\n".encode()

    out, _ = T.merge_pin_text(
        page("Our words."), page("The words."), page("The words.", "And risks.")
    )
    assert b"Our words.\nAnd risks.\n" in out and b"The words." not in out
    for theirs in (("Their words.", "And risks."), ("And risks.", "Their words.")):  # any order
        out, _ = T.merge_pin_text(page("Our words."), page("The words."), page(*theirs))
        assert b"Our words.\nAnd risks.\n" in out and b"Their words." not in out
