"""B-pinsregen-premerge-code: what a merge of a generated block cannot tell is a conflict that names
the command to settle it, never a clean merge with a side missing."""

from __future__ import annotations

import re

import pytest
from test_pins_merge_keeps_both_sides import BASE, HEAD, WIDE, _crlf, _page, _text

from ddflow.api.mergequeue_run import _merge_pin_text
from ddflow.infra import git as G
from ddflow.services import pins_conflict as CF
from ddflow.services import pins_merge as PM
from ddflow.services import pins_text as T

SEE = ["See 1 too", "See 2 too", "See 3 too"]
LONG = [f"| `k{n}` | 1 |" for n in range(9)]


@pytest.mark.parametrize(
    "page",
    [
        "<!-- ddflow:begin N sha=0 -->{}<!-- ddflow:end N -->\n",
        "<!-- ddflow:begin N sha=0 -->| `a` | {} |\n| `z` | 1 |\n<!-- ddflow:end N -->\n",
        "<!-- ddflow:begin N sha=0 -->\n| `a` | {} |\n| `z` | 1 |<!-- ddflow:end N -->\n",
    ],
    ids=["one line", "content after the begin marker", "content before the end marker"],
)
def test_a_block_whose_markers_share_a_line_is_not_merged_and_says_so(page, tmp_path, capsys):
    """No recipe writes one: which part is a row cannot be told, so nothing is half merged."""
    for x in ("ours", "base", "theirs"):
        (tmp_path / x).write_text(page.format(x))
    assert PM.merge_driver([str(tmp_path / x) for x in ("ours", "base", "theirs")]) == 1
    assert (tmp_path / "ours").read_text() == page.format("ours")
    assert "our side only" in capsys.readouterr().err


def test_two_sound_blocks_over_a_malformed_base_are_a_conflict():
    base = _text(*HEAD, "| `a` | 1 |").replace("<!-- ddflow:end", "note <!-- ddflow:end")
    ours = _text(*HEAD, "| `a` | 1 |")
    theirs = _text(*HEAD, "| `a` | 1 |", "| `b` | 2 |")
    out, conflicted = T.merge_pin_text(ours.encode(), base.encode(), theirs.encode())
    assert conflicted and b"| `b` | 2 |" in out
    assert CF.settle("README.md", out.decode()).text == ours


def test_a_row_and_a_note_changed_at_one_place_are_a_conflict():
    """Where their row belongs beside our new note cannot be told: below it, it is in no table."""
    ours = _text(*HEAD, "| `a` | 1 |", "| `x` | 1 |", "Our note.")
    base = _text(*HEAD, "| `a` | 1 |", "A note.")
    theirs = _text(*HEAD, "| `a` | 1 |", "| `y` | 1 |", "A note.")
    out, conflicted = T.merge_pin_text(ours.encode(), base.encode(), theirs.encode())
    assert conflicted and b"| `y` | 1 |" in out
    assert CF.settle("README.md", out.decode()).text == ours


def test_a_conflict_in_a_file_with_windows_line_ends_is_one(tmp_path):
    three = (_page(BASE, x) for x in ("Ours.", "Prose.", "Theirs."))
    out, conflicted = T.merge_pin_text(*map(_crlf, three))
    assert conflicted and b"Ours." in out and b"Theirs." in out
    three = [_text(f"{x} words.", *HEAD, "| `a` | 1 |") for x in ("Our", "The", "Their")]
    out, conflicted = T.merge_pin_text(*map(_crlf, three))
    assert conflicted and T.to_regenerate(out.decode().replace("\r\n", "\n"))
    (tmp_path / "README.md").write_bytes(out)
    (settled,) = CF.settle_files(tmp_path, ["README.md"])  # as `pins regenerate` reads it
    assert settled.refused == [] and settled.text.encode() == _crlf(three[0])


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


def test_a_page_that_only_quotes_the_advice_is_no_conflict(tmp_path):
    """The words of the marker in prose are prose: the merge is clean and says nothing."""
    files = []
    for name, rows in (("ours", {"a.new": "x"}), ("base", {}), ("theirs", {"c.new": "y"})):
        (tmp_path / name).write_text(_page(BASE | rows, f"It ends with: {T.SETTLE}"))
        files.append(str(tmp_path / name))
    assert PM.merge_driver(files) == 0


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


@pytest.mark.parametrize(
    "base", ["", "<!-- ddflow:begin T sha=0 -->\nOld.\n<!-- ddflow:end T -->\n"]
)
def test_an_empty_block_breaks_nothing(base):
    empty = [f"<!-- ddflow:begin T ddflow={v} -->\n<!-- ddflow:end T -->\n" for v in (1, 2)]
    out, conflicted = T.merge_pin_text(empty[0].encode(), base.encode(), empty[1].encode())
    assert (out.decode(), conflicted) == (empty[0], False)  # both say the same: nothing
    full = _text("Words.")
    for ours, theirs in ((empty[0], full), (full, empty[0])):
        out, conflicted = T.merge_pin_text(ours.encode(), b"", theirs.encode())
        assert conflicted and b"Words." in out
        assert CF.settle("README.md", out.decode()).text == ours


def test_two_new_rows_that_only_a_number_makes_one_are_a_conflict():
    """`a` is there twice, so its number names a row: 9 is not one row for that."""
    base = [*HEAD, "| `a` | 1 |", "| `f` | 2 |"]
    ours, theirs = ["| `y` | 9 |", "| `a` | 7 |"], ["| `h` | 9 |"]
    three = (_text(*base, *more) for more in (ours, [], theirs))
    out, conflicted = T.merge_pin_text(*(x.encode() for x in three))
    assert conflicted and all(x in out.decode() for x in ours + theirs)


def test_a_total_in_a_block_left_in_part_a_conflict_is_that_of_the_rows_settling_leaves():
    ours = _text("All 2 knobs", *HEAD, "| `a` | 1 |", "| `x` | 1 |", "Our note.")
    base = _text("All 1 knobs", *HEAD, "| `a` | 1 |", "A note.")
    theirs = _text("All 2 knobs", *HEAD, "| `a` | 1 |", "| `y` | 1 |", "A note.")
    out, conflicted = T.merge_pin_text(ours.encode(), base.encode(), theirs.encode())
    assert conflicted
    assert CF.settle("README.md", out.decode()).text == ours


def test_the_merge_says_how_to_settle_a_file_with_windows_line_ends_too(tmp_path, capsys):
    files = []
    for name, words in (("ours", "Our"), ("base", "The"), ("theirs", "Their")):
        (tmp_path / name).write_bytes(_crlf(_text(f"{words} words.")))
        files.append(str(tmp_path / name))
    assert PM.merge_driver(files) == 1
    assert b"\r\n>>>>>>> theirs" in (tmp_path / "ours").read_bytes()
    assert "`ddflow pins regenerate`" in capsys.readouterr().err


@pytest.mark.parametrize("swap", [False, True], ids=["we reworded", "they reworded"])
def test_a_total_one_side_reworded_over_rows_both_changed_is_a_conflict(swap):
    """Each side swapped the row `m` for its own: all say 2, and there are 3. Only one side has the
    new words, so nothing proves that their number counts the rows."""
    base = _text("All 2 knobs", *HEAD, "| `a` | 1 |", "| `m` | 1 |")
    worded = _text("There are 2 knobs", *HEAD, "| `a` | 1 |", "| `x` | 1 |")
    other = _text("All 2 knobs", *HEAD, "| `a` | 1 |", "| `y` | 1 |")
    ours, theirs = (other, worded) if swap else (worded, other)
    out, conflicted = T.merge_pin_text(ours.encode(), base.encode(), theirs.encode())
    assert conflicted and CF.settle("README.md", out.decode()).text == ours


def test_a_reworded_total_that_is_still_right_is_no_conflict():
    base = _text("All 2 knobs", *HEAD, "| `a` | 1 |", "| `m` | 1 |")
    ours = _text("There are 2 knobs", *HEAD, "| `a` | 2 |", "| `m` | 1 |")
    theirs = _text("All 2 knobs", *HEAD, "| `a` | 1 |", "| `m` | 2 |")
    out, conflicted = T.merge_pin_text(ours.encode(), base.encode(), theirs.encode())
    want = _text("There are 2 knobs", *HEAD, "| `a` | 2 |", "| `m` | 2 |")
    assert (out.decode(), conflicted) == (want, False)


@pytest.mark.parametrize("prose_too", [False, True], ids=["generated text", "and prose"])
def test_the_merge_queue_settles_what_its_pin_step_writes_next_and_nothing_else(prose_too, repo):
    """The queue re-records the pins right after it merged: text both sides reworded in a block is
    no reason to park an item there. Prose is."""
    say = "Top {}.\n" if prose_too else "Top.\n"
    page = {x: say.format(x) + _text(f"{x} words.", *HEAD, "| `a` | 1 |") for x in ("Our", "Their")}

    def put(text: str, branch: str) -> None:
        G.run(repo, "checkout", "-q", "-B", branch, *(["start"] if branch != "start" else []))
        (repo / "PAGE.md").write_text(text)
        G.run(repo, "add", "PAGE.md")
        assert G.run(repo, "commit", "-qm", branch).ok

    put(say.format("The") + _text("The words.", *HEAD, "| `a` | 1 |"), "start")
    put(page["Their"], "theirs")
    put(page["Our"], "ours")
    assert not G.run(repo, "merge", "theirs").ok
    assert _merge_pin_text(repo, "PAGE.md") is not prose_too
    assert bool(G.unmerged(repo)) is prose_too
    if not prose_too:
        assert (repo / "PAGE.md").read_text() == page["Our"]
