"""Any note that names a refusal settles it (B-refusal-prose-note-settles-nothing).

Only an "ID:" heading settled one, so a lane that wrote its reasons in sentences, as the lanes
do, settled nothing. Headings now only choose which text is shown. The notes below are the shapes
the lanes' logs hold.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ddflow.services import refusals_open as RO

#: Lane crlc, 2026-12-31T07:01: the note the closing report's defect was first seen on.
CRLC = (
    "Refusal settlement: RFe7dc658e was correct: 'note' is not a ddflow verb; I used 'session "
    "note'. RF7efb3908 was correct: implement cannot pass with no commit ahead of main; I "
    "committed b769336333 and then recorded it with evidence. RFa2adc3e6 was correct: 'review' "
    "is a section, not a config key; 'config --filter review' was the documented query. "
    "RF04670204 and RF7cba1dc4 were correct: 'gate show' is not a command; 'gate status' "
    "provides the gate guidance. RF3baf36ef was correct: it protected the older confirmed "
    "finding #1 from being overwritten; I used the reported delta-to-record mapping and refuted "
    "#2/#3/#4 with probes instead. RFaf51a596 was correct: job run requires a live claim, which "
    "merge had released; running complete directly succeeded and closed the bug."
)
#: Lane impl-sessionvar, 2027-01-01T10:04 and 2026-12-31T15:18.
LISTED = (
    "Refusals of this stretch settled: RF2fbca3f9, RF4c41db05, RF149c2d1b, RF3628d2ac and the "
    "others listed by stop were right: config --explain is not a command form I used correctly. "
    "No new defect."
)
TWO_BARE = (
    "RF8e2d09bb RFb47bb9ae and the other refusals of this item: right, not defects. "
    "fold_sources.txt and policy.py were leased by other lanes."
)


def _settled(*notes: str, ids: list[str]) -> dict[str, str]:
    events = [
        SimpleNamespace(kind="session.note", ts=str(n), agent="lane", subject="", data={"text": t})
        for n, t in enumerate(notes)
    ]
    found = [RO.Refused(i, "refused", "cmd", "no", True) for i in ids]
    return {r.id: r.settled for r in RO.settled(found, events, lambda ts, agent: True)}


@pytest.mark.parametrize(
    "note, ids",
    [
        (
            CRLC,
            ["RFe7dc658e", "RF7efb3908", "RFa2adc3e6", "RF04670204", "RF7cba1dc4", "RF3baf36ef",
             "RFaf51a596"],
        ),
        (LISTED, ["RF2fbca3f9", "RF4c41db05", "RF149c2d1b", "RF3628d2ac"]),
        (TWO_BARE, ["RF8e2d09bb", "RFb47bb9ae"]),
        ("RF9130f05a was right: x", ["RF9130f05a"]),
        ("RF25a46dac: right. The commit held a leased file.", ["RF25a46dac"]),
    ],
    ids=["crlc", "a list in a sentence", "two bare ids", "ID was right", "heading"],
)  # fmt: skip
def test_every_id_a_note_names_is_settled(note, ids):
    got = _settled(note, ids=ids)

    assert all(got[i].startswith("the lane's reason: ") and i in got[i] for i in ids), got


def test_a_note_in_sentences_shows_each_refusal_its_own():
    got = _settled(CRLC, ids=["RFe7dc658e", "RF7efb3908", "RF7cba1dc4"])

    assert got["RFe7dc658e"].endswith(
        "RFe7dc658e was correct: 'note' is not a ddflow verb; I used 'session note'."
    ), got
    assert (
        "implement cannot pass" in got["RF7efb3908"]
        and "not a ddflow verb" not in got["RF7efb3908"]
    )
    assert "'gate show' is not a command" in got["RF7cba1dc4"] and "RF04670204" in got["RF7cba1dc4"]


@pytest.mark.parametrize(
    "note",
    ["RF00000001: x and RF00000002: y", "RF00000001: x, and RF00000002: y"],
    ids=["and", "comma and"],
)
def test_two_headings_joined_by_and_each_show_their_own(note):
    got = _settled(note, ids=["RF00000001", "RF00000002"])

    assert got == {
        "RF00000001": "the lane's reason: RF00000001: x",
        "RF00000002": "the lane's reason: RF00000002: y",
    }


def test_a_heading_shared_with_and_names_each_with_its_own_id():
    got = _settled("RF00000001 and RF00000002: both expected", ids=["RF00000001", "RF00000002"])

    assert got["RF00000002"] == "the lane's reason: RF00000002: both expected", got


def test_a_heading_is_shown_before_an_earlier_passing_mention():
    got = _settled("saw RF00000001, looking", "RF00000001: it was right", ids=["RF00000001"])

    assert got["RF00000001"] == "the lane's reason: RF00000001: it was right", got


def test_an_id_no_note_names_stays_open():
    assert _settled("RF00000001 was right", ids=["RF00000002"]) == {"RF00000002": ""}


def test_a_note_of_bare_ids_gives_no_reason():
    assert _settled("RF00000001:", ids=["RF00000001"]) == {"RF00000001": ""}
    assert _settled("RF00000001\nRF00000002: seen", ids=["RF00000001"]) == {
        "RF00000001": "named in a note of the lane"
    }


@pytest.mark.parametrize(
    "note",
    [
        "RF00000001 and RF00000002",
        "RF00000001 or RF00000002",
        "RF00000001?",
        "* RF00000001\n* RF00000002",
        "1. RF00000001\n2. RF00000002",
    ],
    ids=["and", "or", "question mark", "bullets", "numbers"],
)
def test_ids_with_no_word_give_no_reason(note):
    assert _settled(note, ids=["RF00000001"]) == {"RF00000001": ""}


def test_a_section_keeps_an_and_of_its_own():
    got = _settled("RF00000001: read and; RF00000002: write", ids=["RF00000001"])

    assert got["RF00000001"] == "the lane's reason: RF00000001: read and", got


@pytest.mark.parametrize("gap", ["\n", "\r\n", "\n\n"], ids=["newline", "crlf", "blank line"])
def test_the_joining_and_is_dropped_before_a_heading_on_the_next_line(gap):
    got = _settled(f"RF00000001: read and{gap}RF00000002: write", ids=["RF00000001"])

    assert got["RF00000001"] == "the lane's reason: RF00000001: read", got
