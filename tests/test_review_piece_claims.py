"""Bf8933b8f09: a part that is sent again in pieces was put to the reviewer as if it were whole, beside
the line counts of the whole file, and a change of 12 lines was cut to shreds. Each of its five
findings called the lines of the other pieces missing, two of them HIGH."""

from __future__ import annotations

import re

import pytest

from ddflow.services import review as RV
from ddflow.services.review import engine as E
from ddflow.services.review import piece_claim as PI
from ddflow.services.review import runner_retry as R

HEAD = "diff --git a/{0} b/{0}\nindex 1111111111..2222222222 100644\n--- a/{0}\n+++ b/{0}\n"
#: The shape of the change of fix-B5caba51ea1: three hunks of one file, six lines added, two removed.
HUNKS = (
    "@@ -18,5 +18,7 @@\n import pytest\n \n+from _cli_helpers import run_cli_here\n from conftest import run_cli\n"
    " from helpers import git\n+from ddflow.services import suitelock\n \n",
    "@@ -40,5 +42,7 @@\n def test_late(\n-    repo, tmp_path, amend\n+    repo, tmp_path, amend, monkeypatch\n ):\n"
    "+    # A busy host: the second suite is held back while the load is high.\n"
    '+    monkeypatch.setattr(suitelock.SIG.HostSignals, "sample", lambda _self: {"load": 9.0})\n'
    "     release = tmp_path\n     began = tmp_path\n",
    "@@ -84,3 +89,3 @@\n     _git(tree)\n-    code = run_cli(tree)\n+    code = run_cli_here(tree)\n     assert code\n",
)
DIFF = HEAD.format("tests/test_x.py") + "".join(HUNKS)
CUT = f"{RV.TRUNCATED} no tokens"
OK = "STATUS: NO FINDINGS"


def _changed(text: str) -> list[str]:
    """Every line a hunk of ``text`` adds or removes: what stands above the first ``@@`` is no line."""
    hunks = [part.partition("\n@@")[2] for part in re.split(r"(?m)^diff --git ", text)[1:]]
    return [ln for h in hunks for ln in h.splitlines()[1:] if ln[:1] in ("+", "-")]


def test_a_small_part_is_cut_in_halves_and_not_to_shreds():
    pieces = R._halves(DIFF)
    assert 2 <= len(pieces) <= 3, [len(p) for p in pieces]
    assert sorted(ln for p in pieces for ln in _changed(p)) == sorted(_changed(DIFF))
    again = [q for p in pieces for q in (R._halves(p) or [p])]
    assert len(again) <= 3 * len(pieces) and all(_changed(q) for q in again), "each holds a change"


@pytest.mark.parametrize(
    "line", ["+++ i;", "--- an old remark", "+", "-"], ids=["++ i", "-- remark", "added", "removed"]
)
def test_no_changed_line_is_taken_for_the_name_of_a_file(line):
    """A hunk whose only change reads like `+++ b/x` was taken for context and not sent."""
    context = "".join(f" row_{n} = {n};\n" for n in range(6))
    old, new = (6, 7) if line[0] == "+" else (7, 6)
    first = f"@@ -1,6 +1,7 @@\n{context}+int x = 1;\n"
    diff = HEAD.format("a.c") + first + f"@@ -40,{old} +41,{new} @@\n{context}{line}\n"
    pieces = R._halves(diff)
    assert len(pieces) > 1
    assert [ln for p in pieces for ln in _changed(p)] == ["+int x = 1;", line]


@pytest.mark.parametrize("width", [1, 30, 90], ids=lambda n: f"width {n}")
@pytest.mark.parametrize("lines", [1, 3, 20], ids=lambda n: f"{n} lines")
@pytest.mark.parametrize("hunks", [1, 2, 7, 20], ids=lambda n: f"{n} hunks")
@pytest.mark.parametrize("files", [1, 2, 5, 20], ids=lambda n: f"{n} files")
def test_a_part_of_any_shape_makes_two_or_three_pieces(files, hunks, lines, width):
    """Three sizes were wrong in turn: small hunks, many hunks, many files."""
    one = "".join(
        f"@@ -{100 * h + 1},0 +{100 * h + 1},{lines} @@\n" + f"+{'x' * width}\n" * lines
        for h in range(hunks)
    )
    diff = "".join(HEAD.format(f"f{n}.py") + one for n in range(files))
    pieces = R._halves(diff)
    if files * hunks * lines == 1:
        return  # one line: there is nothing to halve
    assert len(pieces) in (2, 3), [len(_changed(p)) for p in pieces]
    assert sum(len(_changed(p)) for p in pieces) == files * hunks * lines


def test_a_very_small_part_is_halved_too():
    diff = (
        HEAD.format("a.py") + "@@ -0,0 +1,4 @@\n" + "".join(f"+value_{n} = {n}\n" for n in range(4))
    )
    assert [len(_changed(p)) for p in R._halves(diff)] == [2, 2]


def test_one_changed_line_in_much_context_is_still_asked_again(monkeypatch):
    """Only one piece holds the change: the others are left out, and the part is not given up."""
    context = "".join(f" row_{n} = {n}\n" for n in range(60))
    diff = HEAD.format("a.py") + f"@@ -1,60 +1,61 @@\n{context}+last = 1\n"
    (piece,) = R._halves(diff)
    assert _changed(piece) == ["+last = 1"] and len(piece) < len(diff)
    asked, res = _asked(monkeypatch, lambda k, _u: ("", CUT) if k == 1 else (OK, ""), diff)
    assert res.status == RV.REVIEWED and len(asked) == 2
    assert "all its changes are here" in " ".join(asked[1].split())


def test_of_context_only_that_is_sent_which_carries_a_file():
    """A part can begin with the unchanged end of a long file: its name is not lost, and no more."""
    context = "".join(f" row_{n} = {n}\n" for n in range(60))
    tail = HEAD.format("long.py") + "@@ -500,2 +510,2 @@\n a = 1\n b = 2\n"
    body = f"@@ -1,60 +1,61 @@\n{context}+last = 1\n"
    pieces = R._halves(tail + HEAD.format("b.py") + body)
    assert sum("long.py" in p for p in pieces) == 1
    assert sum(len(_changed(p)) for p in pieces) == 1
    assert not [p for p in pieces if "long.py" not in p and not _changed(p)]


def test_a_file_that_is_only_renamed_is_kept():
    rename = "diff --git a/old.py b/new.py\nsimilarity index 100%\nrename from old.py\nrename to new.py\n"
    assert any("rename to new.py" in p for p in R._halves(rename + DIFF))


def _asked(monkeypatch, replies, diff: str = DIFF) -> tuple[list[str], RV.ReviewResult]:
    seen: list[str] = []

    def chat(_rev, _system, user, *_a):
        seen.append(user)
        return replies(len(seen), user)

    monkeypatch.setattr(RV, "_chat", chat)
    rev = RV.Reviewer(name="r", base_url="http://unused/v1", model="m", hedge=1, max_concurrency=1)
    return seen, RV.review(rev, diff, "the intent", manifest="- tests/test_x.py +6 -2")


def test_a_piece_says_which_one_it_is_and_where_the_rest_is(monkeypatch):
    asked, res = _asked(monkeypatch, lambda k, _u: ("", CUT) if k == 1 else (OK, ""))
    assert res.status == RV.REVIEWED
    total = len(asked) - 1
    for n, text in enumerate(asked[1:], 1):
        flat = " ".join(text.split())
        assert f"this is piece {n} of {total} of it" in flat
        assert "was cut again to fit" in flat and "tests/test_x.py" in flat
        assert "no lines are missing because this piece does not show them" in flat
        assert "Anything else that is incomplete is a defect" not in flat
    assert "piece" not in asked[0].split("## Diff")[1]


def _finding(severity: str, location: str, text: str) -> str:
    return f"FINDING {severity} {location}\n{text}\n\nSTATUS: FINDINGS 1"


def test_a_claim_that_something_is_missing_gets_a_note_and_nothing_else(monkeypatch):
    """The coordinator: ddflow does not set a finding aside and does not lower it."""
    said = "`run_cli_here` is called but is never defined or imported anywhere in this change."

    def reply(k, user):
        if k == 1:
            return "", CUT
        return (_finding("HIGH", "tests/test_x.py:90", said), "") if "(tree)" in user else (OK, "")

    _seen, res = _asked(monkeypatch, reply)
    (found,) = res.findings
    assert found.severity == "HIGH" and not found.malformed, "it still needs a verdict"
    assert found.detail.endswith(said) and found.detail.startswith("(ddflow:")
    assert "tests/test_x.py:20: from _cli_helpers import run_cli_here" in found.detail
    assert found.digest == RV.finding_digest("HIGH", found.location, found.title, said)


def _note(detail: str, *, seen_whole: bool = False, pieces: int = 3) -> str:
    f = RV.Finding(
        severity="HIGH", title="t", detail=detail, location="tests/test_x.py:90", chunk=1
    )
    res = RV.ReviewResult("r", "m", "")
    res.findings = [f]
    PI.note(res, [DIFF], {} if seen_whole else {1: pieces})
    return f.detail.removesuffix(detail)


@pytest.mark.parametrize(
    "claim",
    [
        "The mock of the load is missing: `monkeypatch.setattr` appears nowhere.",
        "`suitelock` is absent from the imports.",
        "The diff does not contain `SIG.HostSignals`.",
        "`suitelock` is used but not defined.",
        "`suitelock` isn't defined.",
        "The import of `suitelock` doesn't appear.",
    ],
)
def test_the_note_names_the_place(claim):
    assert "is in this change" in _note(claim) and "tests/test_x.py:" in _note(claim)


def test_what_is_found_nowhere_is_not_said_to_be_there():
    note = _note("The teardown `restore_load()` is missing.")
    assert "is in this change" not in note and "in pieces, one at a time" in note


@pytest.mark.parametrize(
    "detail, whole",
    [("`run_cli_here` returns a tuple of three.", False), ("`suitelock` is missing.", True)],
    ids=["no claim of absence", "the reviewer saw it all"],
)
def test_other_findings_stay_as_they_are(detail, whole):
    assert _note(detail, seen_whole=whole) == ""


def test_a_line_that_the_change_removes_is_no_proof():
    """What is only in a removed line is not there any more."""
    assert "is in this change" not in _note("The call `code = run_cli(tree)` is missing.")


def test_a_part_of_several_says_where_in_another_part():
    other = HEAD.format("b.py") + "@@ -1 +1,2 @@\n a = 1\n+def helper():\n"
    f = RV.Finding("HIGH", "t", "`helper` is never defined.", "tests/test_x.py:90", chunk=1)
    res = RV.ReviewResult("r", "m", "")
    res.findings = [f]
    PI.note(res, [DIFF, other], {})
    assert "b.py:2: def helper():" in f.detail


def test_the_ordinary_note_of_a_cut_is_as_before():
    assert E.cut_note([DIFF], 1, DIFF) == ""


def test_the_note_goes_to_the_part_that_was_cut(monkeypatch):
    """The second of two parts is lost: its findings get the note, those of the first do not say so."""
    other = HEAD.format("b.py") + "@@ -1 +1,2 @@\n a = 1\n+def helper():\n"
    gone = "The teardown `restore_load()` is missing."
    count = 0

    def chat(_rev, _system, user, *_a):
        nonlocal count
        count += 1
        if "def helper" in user:
            return _finding("LOW", "b.py:2", gone), ""
        if count == 2:
            return "", CUT
        return (_finding("HIGH", "tests/test_x.py:90", gone), "") if "(tree)" in user else (OK, "")

    monkeypatch.setattr(RV, "_chat", chat)
    rev = RV.Reviewer(
        name="r", base_url="http://unused/v1", model="m", hedge=1, max_concurrency=1,
        max_chunk_chars=len(DIFF) + 10,
    )  # fmt: skip
    res = RV.review(rev, other + DIFF, "the intent")
    notes = {
        f.location: f.detail.startswith("(ddflow: the reviewer was sent") for f in res.findings
    }
    assert res.chunks_total == 2 and notes == {"b.py:2": False, "tests/test_x.py:90": True}
