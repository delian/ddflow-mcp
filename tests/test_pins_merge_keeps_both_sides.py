"""B-pinsregen-premerge-code: a merge where both sides changed one generated table kept the
branch's whole table, so main's new rows were gone, with exit 0 and no word about it. In a
linked worktree nothing re-records the table afterwards."""

from __future__ import annotations

import random
import re

import pytest

from ddflow.core.digest import content_digest
from ddflow.infra.fsio import Managed
from ddflow.services import pins_conflict as CF
from ddflow.services import pins_merge as PM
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


def _crlf(text: str) -> bytes:
    return text.replace("\n", "\r\n").encode()


@pytest.mark.parametrize("theirs_too", [True, False], ids=["both", "ours only"])
def test_a_file_with_windows_line_ends_is_merged_too_and_keeps_them(theirs_too):
    ours, theirs = _page(BASE | {"a.new": "x"}), _page(BASE | {"c.new": "y"})
    end = _crlf if theirs_too else str.encode
    out, conflicted = T.merge_pin_text(_crlf(ours), end(_page(BASE)), end(theirs))
    assert (out, conflicted) == (_crlf(_page(BASE | {"a.new": "x", "c.new": "y"})), False)


def test_a_conflict_in_a_file_with_windows_line_ends_is_one(tmp_path):
    three = (_page(BASE, x) for x in ("Ours.", "Prose.", "Theirs."))
    out, conflicted = T.merge_pin_text(*map(_crlf, three))
    assert conflicted and b"Ours." in out and b"Theirs." in out
    three = [_text(f"{x} words.", *HEAD, "| `a` | 1 |") for x in ("Our", "The", "Their")]
    out, conflicted = T.merge_pin_text(*map(_crlf, three))
    assert conflicted and T.to_regenerate(out.decode().replace("\r\n", "\n"))
    (tmp_path / "README.md").write_bytes(out)
    (settled,) = CF.settle_files(tmp_path, ["README.md"])  # as `pins regenerate` reads it
    assert settled.refused == [] and settled.text == three[0]


@pytest.mark.parametrize("failing", [1, 2], ids=["the prose", "the block"])
def test_a_merge_that_git_could_not_run_is_no_clean_merge(failing, monkeypatch, tmp_path, capsys):
    real, calls = T._merge_file, []

    def merge_file(*a):
        calls.append(a)
        return (-1, b"") if len(calls) == failing else real(*a)

    monkeypatch.setattr(T, "_merge_file", merge_file)
    files = []
    for name, new in (("ours", {"a.new": "x"}), ("base", {}), ("theirs", {"c.new": "y"})):
        (tmp_path / name).write_text(_page(BASE | new))
        files.append(str(tmp_path / name))
    assert PM.merge_driver(files) == 1
    assert len(calls) >= failing and "`a.new`" in (tmp_path / "ours").read_text()
    assert capsys.readouterr().err.strip()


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


def test_the_tool_names_the_row_even_when_every_group_has_one():
    """The group column is unique by chance then: the marked name is still what the row is about."""
    base = [("Queue", "next", "core"), ("Rules", "rule", "all")]
    ours = [("Queue", "next", "standard"), ("Rules", "rule", "all")]
    theirs = [("Other", "next", "core"), ("Rules", "rule", "all")]
    out, conflicted = T.merge_pin_text(*(_tools(*r).encode() for r in (ours, base, theirs)))
    assert (out.decode(), conflicted) == (_tools(*ours), False)


def _text(*lines: str) -> str:
    """A generated block with a sentence, as README/tools has, above its table."""
    body = "".join(f"{x}\n" for x in lines)
    sha = content_digest(body.rstrip("\n"), length=12)
    return f"<!-- ddflow:begin T sha={sha} -->\n{body}<!-- ddflow:end T -->\n"


HEAD = ("", "| Knob | N |", "|---|---|")


def test_a_line_only_they_added_beside_one_only_we_reworded_is_kept():
    three = (_text("Our words."), _text("The words."), _text("The words.", "And risks."))
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    assert (out.decode(), conflicted) == (_text("Our words.", "And risks."), False)


def test_text_both_sides_reworded_is_a_conflict_that_says_how_to_settle_it():
    """No rule can tell which of their lines replaced ours, so nothing is guessed or dropped."""
    three = (
        _text("Our words.", *HEAD, "| `a` | 1 |", "| `x` | 1 |"),
        _text("The words.", *HEAD, "| `a` | 1 |"),
        _text("Their words.", "And risks.", *HEAD, "| `a` | 1 |", "| `y` | 1 |"),
    )
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    text = out.decode()
    assert conflicted
    for kept in ("Our words.", "Their words.", "And risks.", "| `x` | 1 |", "| `y` | 1 |"):
        assert text.count(kept) == 1, kept
    (marker,) = re.findall(r"^>{7} .*$", text, re.M)
    assert "`ddflow pins regenerate`" in marker


@pytest.mark.parametrize("swap", [False, True], ids=["they reworded", "we reworded"])
def test_a_reworded_total_and_a_changed_one_are_a_conflict_not_two_lines(swap):
    """The rows say 4, the new sentence was written of 3: no side has the line to keep."""
    counted = _text("All 4 knobs", *HEAD, "| `a` | 1 |", "| `x` | 1 |")
    base = _text("All 3 knobs", *HEAD, "| `a` | 1 |")
    worded = _text("There are 3 knobs", *HEAD, "| `a` | 1 |")
    ours, theirs = (worded, counted) if swap else (counted, worded)
    out, conflicted = T.merge_pin_text(ours.encode(), base.encode(), theirs.encode())
    text = out.decode()
    assert conflicted and "`ddflow pins regenerate`" in text
    first, second = text.index("All 4 knobs"), text.index("There are 3 knobs")
    assert min(first, second) < text.index("=======") < max(first, second)
    assert text.count("| `x` | 1 |") == 1


def test_a_total_one_side_reworded_and_the_other_left_alone_takes_the_new_words():
    base = _text("All 3 knobs", *HEAD, "| `a` | 1 |")
    ours = _text("All 3 knobs", *HEAD, "| `a` | 2 |")
    theirs = _text("There are 3 knobs", *HEAD, "| `a` | 1 |")
    out, conflicted = T.merge_pin_text(ours.encode(), base.encode(), theirs.encode())
    assert (out.decode(), conflicted) == (
        _text("There are 3 knobs", *HEAD, "| `a` | 2 |"),
        False,
    )


def test_a_page_that_only_quotes_the_advice_is_no_conflict(tmp_path):
    """The words of the marker in prose are prose: the merge is clean and says nothing."""
    files = []
    for name, rows in (("ours", {"a.new": "x"}), ("base", {}), ("theirs", {"c.new": "y"})):
        (tmp_path / name).write_text(_page(BASE | rows, f"It ends with: {T.SETTLE}"))
        files.append(str(tmp_path / name))
    assert PM.merge_driver(files) == 0


@pytest.mark.parametrize("line", ["Mode 2 is enabled", "2 knobs", "(1 of the 2)"])
def test_a_number_that_never_changed_is_a_total_only_when_it_says_of_what(line):
    """Each side swapped one row for another, so all three have two rows and the merge three."""
    three = (
        _text(line, *HEAD, "| `a` | 1 |", "| `x` | 1 |"),
        _text(line, *HEAD, "| `a` | 1 |", "| `m` | 1 |"),
        _text(line, *HEAD, "| `a` | 1 |", "| `y` | 1 |"),
    )
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    said = line.replace("2 knobs", "3 knobs").replace("the 2", "the 3")
    want = _text(said, *HEAD, "| `a` | 1 |", "| `x` | 1 |", "| `y` | 1 |")
    assert (out.decode(), conflicted) == (want, False)


def test_a_setting_that_happens_to_follow_the_row_count_is_no_total():
    rows = ["| `a` | 1 |", "| `b` | 1 |"]
    three = (
        _text("Mode 3 is enabled", *HEAD, *rows, "| `x` | 1 |"),
        _text("Mode 2 is enabled", *HEAD, *rows),
        _text("Mode 4 is enabled", *HEAD, *rows, "| `y` | 1 |", "| `z` | 1 |"),
    )
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    added = (f"| `{k}` | 1 |" for k in "xyz")
    assert (out.decode(), conflicted) == (_text("Mode 3 is enabled", *HEAD, *rows, *added), False)


SEE = ["See 1 too", "See 2 too", "See 3 too"]


@pytest.mark.parametrize(
    ("ours", "theirs"),
    [
        ([SEE[0], "New.", SEE[1], SEE[2]], ["End."]),  # they dropped them all
        ([SEE[0], "See 5 too", SEE[2]], SEE[1:]),  # they dropped the first, we changed the next
        (["See 7 too", SEE[1], "See 8 too"], [SEE[0], "See 9 too", SEE[2]]),
    ],
)
def test_which_of_several_numbered_lines_was_changed_is_not_guessed(ours, theirs):
    three = (_text(*x) for x in (ours, SEE, theirs))
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    text = out.decode()
    assert conflicted and "`ddflow pins regenerate`" in text
    assert CF.settle("README.md", text).text == _text(*ours)


def test_the_same_line_twice_is_two_lines():
    ours, base, theirs = ["Same.", "New.", "Same."], ["Same.", "Same."], ["End."]
    out, conflicted = T.merge_pin_text(*(_text(*x).encode() for x in (ours, base, theirs)))
    assert (out.decode(), conflicted) == (_text("New.", "End."), False)


def test_a_total_is_one_that_every_side_states():
    """Three copies on our side are not one on each."""
    rows = [f"| `{x}` | 1 |" for x in "abc"]
    ours = _text(*["3 knobs"] * 3, *HEAD, *rows[:2], "| `x` | 1 |")
    base, theirs = _text(*HEAD, *rows), _text(*HEAD, *rows[:2], "| `y` | 1 |")
    out, conflicted = T.merge_pin_text(ours.encode(), base.encode(), theirs.encode())
    assert out.decode().count("3 knobs") == 3 and not conflicted


WIDE = ["", "| Knob | N | Set |", "|---|---|---|"]
LONG = [f"| `k{n}` | 1 |" for n in range(9)]


@pytest.mark.parametrize(
    ("ours", "theirs"),
    [
        (
            ["", "| My knob | N |", HEAD[2], "| `a` | 1 |"],
            ["", "| Their | N |", HEAD[2], "| `a` | 1 |"],
        ),
        ([*HEAD, "| `a` | 1 |", "| `x` | 1 |"], [*WIDE, "| `a` | 1 | - |"]),  # they added a column
        ([*WIDE, "| `a` | 1 | - |"], [*HEAD, "| `a` | 1 |", "| `x` | 1 |"]),
        ([*HEAD, *LONG, "| `z` | 1 |"], [*WIDE, *LONG]),
    ],
    ids=["both renamed it", "they widened it", "we widened it", "far from the new row"],
)
def test_two_heads_of_one_table_are_a_conflict(ours, theirs):
    """A row of one width under the head of the other is no table."""
    base = [*HEAD, *LONG] if LONG[0] in ours else [*HEAD, "| `a` | 1 |"]
    three = (_text(*x) for x in (ours, base, theirs))
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    assert conflicted and "`ddflow pins regenerate`" in out.decode()
    assert CF.settle("README.md", out.decode()).text == _text(*ours)


@pytest.mark.parametrize(
    ("ours", "theirs", "total"),
    [
        (["| My | N |", HEAD[2], "| `a` | 1 |"], ["| Their | N |", HEAD[2], "| `a` | 1 |"], 1),
        (["| My | N |", HEAD[2], "| `a` | 1 |"], [*HEAD[1:], "| `a` | 1 |", "| `y` | 1 |"], 1),
        (
            ["Our.", *HEAD, "| `a` | 1 |", "| `x` | 1 |"],
            ["Their.", *HEAD, "| `a` | 1 |", "| `y` | 1 |"],
            3,
        ),
    ],
    ids=["two heads", "and they added a row", "only the text is in conflict"],
)
def test_a_total_beside_a_conflict_is_that_of_the_table_that_settling_leaves(ours, theirs, total):
    base = [*(HEAD[1:] if total == 1 else ["Old.", *HEAD]), "| `a` | 1 |"]
    three = [
        f"{sum(x.startswith('| `') for x in side)} knobs in all.\n{_text(*side)}"
        for side in (ours, base, theirs)
    ]
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    settled = CF.settle("README.md", out.decode()).text
    assert conflicted and settled.startswith(f"{total} knobs in all.\n")
    assert settled.count("\n| `") == total


def test_the_head_both_changed_alike_stays_above_the_rows():
    rows = ["| `a` | 1 | - |", "| `b` | 1 | - |"]
    three = (
        _text(*WIDE, *rows, "| `x` | 1 | - |"),
        _text(*HEAD, "| `a` | 1 |", "| `b` | 1 |"),
        _text(*WIDE, *rows, "| `m` | 1 | - |"),
    )
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    want = _text(*WIDE, *rows, "| `m` | 1 | - |", "| `x` | 1 | - |")
    assert (out.decode(), conflicted) == (want, False)


def test_two_totals_of_one_form_do_not_take_each_others_numbers():
    """Which of the two a line is cannot be told by its form, so both stay as they were."""
    said = ["3 knobs (see 1)", "3 knobs (see 2)"]
    rows = [f"| `{x}` | 1 |" for x in "ab"]
    three = (_text(*said, *HEAD, *rows, f"| `{x}` | 1 |") for x in "xmy")
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    want = _text(*said, *HEAD, *rows, "| `x` | 1 |", "| `y` | 1 |")
    assert (out.decode(), conflicted) == (want, False)


@pytest.mark.parametrize("theirs", ["| `y` | 1 |", "| `x` | 1 |"], ids=["other", "same"])
def test_a_block_both_sides_added_is_a_conflict_unless_it_is_the_same(theirs):
    """With no common base there is no telling what a total was, so nothing is guessed."""
    a, b = (_text("All 1 knobs", *HEAD, row) for row in ("| `x` | 1 |", theirs))
    out, conflicted = T.merge_pin_text(f"Top.\n{a}".encode(), b"Top.\n", f"Top.\n{b}".encode())
    if a == b:
        assert (out.decode(), conflicted) == (f"Top.\n{a}", False)
        return
    text = out.decode()
    assert conflicted and "| `x` | 1 |" in text and "| `y` | 1 |" in text
    settled = CF.settle("README.md", text)
    assert settled.refused == [] and settled.text == f"Top.\n{a}"


@pytest.mark.parametrize("gone", ["ours", "theirs", "both"])
@pytest.mark.parametrize("changed", [False, True])
def test_a_block_that_was_removed_does_not_come_back(gone, changed):
    block, other = _text("All 1 knobs"), _text("All 2 knobs" if changed else "All 1 knobs")
    ours = "Top.\n" + ("" if gone != "theirs" else other)
    theirs = "Top.\n" + ("" if gone != "ours" else other)
    out, conflicted = T.merge_pin_text(ours.encode(), f"Top.\n{block}".encode(), theirs.encode())
    assert (out.decode(), conflicted) == ("Top.\n", False)


def test_the_command_it_names_settles_it():
    """`pins regenerate` takes a side of a conflict in a generated region, then re-records: what it
    is left with must not read as edited by hand, which the recipe refuses to rewrite."""
    ours, base, theirs = (
        _text(f"{w} words.", *HEAD, "| `a` | 1 |") for w in ("Our", "The", "Their")
    )
    out, conflicted = T.merge_pin_text(ours.encode(), base.encode(), theirs.encode())
    assert conflicted
    settled = CF.settle("README.md", out.decode())
    assert settled.refused == [] and settled.text == ours


def test_the_merge_says_it_too(tmp_path, capsys):
    files = []
    for name, words in (("ours", "Our"), ("base", "The"), ("theirs", "Their")):
        (tmp_path / name).write_text(_text(f"{words} words."))
        files.append(str(tmp_path / name))
    assert PM.merge_driver(files) == 1
    assert "`ddflow pins regenerate`" in capsys.readouterr().err


@pytest.mark.parametrize("now", [(), ("New.",)], ids=["both dropped it", "both wrote the same"])
def test_text_both_sides_changed_alike_is_no_conflict(now):
    three = (
        _text(*HEAD, "| `a` | 2 |", *now),
        _text(*HEAD, "| `a` | 1 |", "Old."),
        _text(*HEAD, "| `a` | 3 |", *now),
    )
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    assert (out.decode(), conflicted) == (three[0], False)


def test_a_managed_block_is_stamped_its_own_way():
    """`fsio.Managed` counts the last newline into its stamp, README's regions do not."""
    region = Managed("rules")

    def page(*names: str) -> str:
        rows = "".join(f"| `{n}` | 1 |\n" for n in names)
        return region.render(f"| R | N |\n|---|---|\n{rows}")

    out, conflicted = T.merge_pin_text(
        *(x.encode() for x in (page("a", "b", "z"), page("a", "z"), page("a", "c", "z")))
    )
    assert (out.decode(), conflicted) == (page("a", "b", "c", "z"), False)
    assert region.state(out.decode()) == region.state(page("a", "z")) != "edited"


@pytest.mark.parametrize("edited", [0, 2], ids=["ours", "theirs"])
def test_a_block_edited_by_hand_does_not_come_out_with_a_clean_stamp(edited):
    pages = [_page(BASE | {"b.x": "x"}), _page(BASE), _page(BASE | {"b.y": "y"})]
    pages[edited] = pages[edited].replace("| `a.one` | `1` |", "| `a.one` | `by hand` |")
    out = T.merge_pin_text(*(x.encode() for x in pages))[0].decode()
    assert "by hand" in out and "`b.x`" in out and "`b.y`" in out
    sha, body = re.search(r"sha=(\w+) -->\n(.*)\n<!-- ddflow:end", out, re.S).groups()
    assert content_digest(body, length=12) != sha


def test_two_tables_that_count_alike_each_keep_their_own_total():
    """README holds several, and prose that counts in the same words: a total may not be written
    into another table, whichever comes first, and each stays stamped for what it says."""

    def block(name: str, *keys: str) -> str:
        body = f"All {len(keys)} knobs\n\n| Knob | N |\n|---|---|\n"
        body += "\n".join(f"| `{k}` | 1 |" for k in keys)
        sha = content_digest(body, length=12)
        return f"<!-- ddflow:begin {name} sha={sha} -->\n{body}\n<!-- ddflow:end {name} -->\n"

    def page(a: tuple, b: tuple) -> str:
        return f"All {len(a)} knobs\n" + block("A", *a) + "Between.\n" + block("B", *b)

    grown, alike = (("a", "x"), ("a",), ("a", "y")), (("a", "z"), ("a",), ("a", "z"))
    for first, second, want in (
        (grown, alike, page(("a", "x", "y"), ("a", "z"))),
        (alike, grown, page(("a", "z"), ("a", "x", "y"))),
    ):
        three = (page(f, s).encode() for f, s in zip(first, second, strict=True))
        out, conflicted = T.merge_pin_text(*three)
        assert not conflicted
        # the sentence outside could be about either: only the tables themselves are certain
        assert out.decode().split("\n", 1)[1] == want.split("\n", 1)[1]
