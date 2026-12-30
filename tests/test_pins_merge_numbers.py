"""The merge of a pin file changes a number only when it is a count of the table's rows
(B-pins-merge-strips-leading-zeros).

A line that states a table's row count had every one of its numbers written anew: 00:05 came out as
0:5 and 40,000 as 40,0, in a merge that reported no conflict.
"""

import pytest

from ddflow.services import pins_text as PT


def _file(rows: int, line: str, *, inside: bool = False, added: str = "") -> bytes:
    """A pin file with a table of ``rows`` rows (and one more, ``added``) and a ``line`` that states
    their count."""
    names = [f"a.k{n:02}" for n in range(rows)] + ([added] if added else [])
    table = "\n".join(["| Setting | Default |", "|---|---|", *(f"| `{n}` | `1` |" for n in names)])
    body = f"{line}\n\n{table}" if inside else table
    block = f"<!-- ddflow:begin README/knobs -->\n{body}\n<!-- ddflow:end README/knobs -->"
    prose = "" if inside else f"{line}\n"
    return f"# Guide\n\n{prose}\nWords.\n\n{block}\n".encode()


def _merged(ours: bytes, base: bytes, theirs: bytes) -> str:
    text, conflicted = PT.merge_pin_text(ours, base, theirs)
    assert not conflicted, text.decode()
    return text.decode()


def _both_added(line: str, **kw) -> str:
    """The merge of two sides that each added a row to 40: ``line`` has N where the count is."""
    return _merged(
        _file(40, line.replace("N", "41"), added="b.ours", **kw),
        _file(40, line.replace("N", "40"), **kw),
        _file(40, line.replace("N", "41"), added="c.theirs", **kw),
    )


@pytest.mark.parametrize("inside", [False, True], ids=["in the prose", "in the block"])
@pytest.mark.parametrize(
    "other",
    ["at 00:05", "of 40,000 calls", "since 2026-01-05", "in 007 steps", "from 40:40 on", "for 0 s"],
)
def test_the_count_is_corrected_and_the_other_numbers_keep_their_text(other, inside):
    text = _both_added(f"All N knobs, {other}.", inside=inside)
    assert f"All 42 knobs, {other}.\n" in text, text[:200]


@pytest.mark.parametrize("line", ["40,000 knobs of old", "at 40:05 and 40 more", "0040 knobs"])
def test_a_part_of_a_longer_number_is_no_count(line):
    """40 rows were there, and 40 is what the line has: of forty thousand, or of a time."""
    ours, theirs = _file(40, line, added="b.ours"), _file(40, line, added="c.theirs")
    text = _merged(ours, _file(40, line), theirs)
    assert f"\n{line}\n" in text, text[:120]


@pytest.mark.parametrize("inside", [False, True], ids=["in the prose", "in the block"])
@pytest.mark.parametrize(
    ("was", "now"), [("40,000", "50,000"), ("00:05", "00:15"), ("7 s", "9 s"), ("1.5", "2.5")]
)
def test_what_only_their_side_changed_is_not_undone(was, now, inside):
    line = "All 40 knobs, every {}, are here."
    ours = _file(40, line.format(was), inside=inside)
    text = _merged(ours, ours, _file(40, line.format(now), inside=inside))
    assert line.format(now) in text, text[:200]


@pytest.mark.parametrize("line", ["Once 1,040 knobs.", "Of 9,040 tools at most."])
def test_a_part_of_a_longer_number_makes_no_total_out_of_date(line):
    """That is a conflict of the whole block; 040 of 1,040 is not the 40 rows there were."""
    assert f"\n{line}\n" in _both_added(line, inside=True)


def test_the_reported_line():
    """Of a table with two rows; all three versions agree on the line."""
    table = "| a | b |\n|---|---|\n| x | 1 |\n| y | 2 |"
    line = "At 00:05 we saw 2 rows, limit 200,000"
    assert PT._recounted(line, [(line, table)] * 3, table) == line
