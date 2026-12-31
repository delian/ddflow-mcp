"""Where a file is cut into review pieces, and what a piece says of it (B345c5d7bbf).

A piece ended after a test's first lines and the next one began with its last: every reviewer said
that the test never used its parameter."""

from __future__ import annotations

import re

import pytest

from ddflow.services import review as RV

PLAN = "STATUS: NO FINDINGS"


def _new(name: str, body: str) -> str:
    lines = body.splitlines()
    return (
        f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{x}\n" for x in lines)
    )


def _test(n: int, lines: int = 6) -> str:
    body = "".join(f"    value_{n}_{i} = given + {i}\n" for i in range(lines))
    return (
        f'@pytest.mark.parametrize("given", [{n}])\ndef test_{n}(given):\n{body}\n'
        f"    assert value_{n}_0 == given\n\n\n"
    )


def _added(piece: str) -> list[str]:
    return [x[1:] for x in piece.split("+++ ", 1)[1].splitlines()[1:] if x.startswith("+")]


@pytest.mark.parametrize("budget", [900, 1200, 1500, 2500])
def test_a_file_is_cut_between_its_functions(budget):
    diff = _new("tests/test_x.py", "".join(_test(n) for n in range(20)))
    pieces = RV.split_diff(diff, budget)
    assert len(pieces) > 1 and all(len(p) <= budget for p in pieces)
    for piece in pieces:
        text = "\n".join(_added(piece))
        assert text.startswith("@pytest.mark"), "the decorator stays with its function"
        assert text.count("(given):") == text.count("    assert "), "no function in two pieces"


def test_every_line_is_sent_once_under_a_right_range():
    diff = _new("x.py", "".join(_test(n) for n in range(20)))
    pieces = RV.split_diff(diff, 1000)
    assert [x for p in pieces for x in _added(p)] == _added(diff)
    at = 1
    for piece in pieces:
        start, count = map(int, re.search(r"\+(\d+),(\d+) @@", piece).groups())
        assert start == at and count == len(_added(piece))
        at += count


def test_a_piece_is_at_least_half_full_before_it_is_cut_early():
    """A blank line near the top is no place to cut: it would send many small requests."""
    diff = _new("x.py", "import os\n\n" + "".join(f"value_{i} = {i}\n" for i in range(200)))
    pieces = RV.split_diff(diff, 1000)
    assert all(len(p) > 900 for p in pieces[:-1])


@pytest.mark.parametrize("wide", [40, 3000])
def test_a_function_or_a_line_longer_than_a_piece_is_still_cut(wide):
    body = "def long():\n" + "".join(f"    a_{i} = '{'x' * wide}'\n" for i in range(60))
    pieces = RV.split_diff(_new("x.py", body), 1000)
    assert sum(len(_added(p)) for p in pieces) == 61 and all(_added(p) for p in pieces)


def _prompts(monkeypatch, diff: str, budget: int, *, truncated: bool = False) -> list[str]:
    seen: list[str] = []

    def chat(_rev, _system, user, *_a):
        seen.append(user)
        return ("", f"{RV.TRUNCATED} no tokens") if truncated and len(seen) == 1 else (PLAN, "")

    monkeypatch.setattr(RV, "_chat", chat)
    rev = RV.Reviewer(
        name="r", base_url="http://unused/v1", model="m", max_chunk_chars=budget, hedge=1,
        max_concurrency=1,
    )  # fmt: skip
    assert RV.review(rev, diff, "the intent").status == RV.REVIEWED
    return seen


def test_a_piece_says_that_its_file_goes_on_in_another(monkeypatch):
    whole = _new("a.py", "a = 1\n")
    long = _new("b.py", "def long():\n" + "".join(f"    a_{i} = {i}\n" for i in range(150)))
    first, second, *_, last = _prompts(monkeypatch, whole + long, 1200)
    goes_on, began = "b.py goes on in part", "b.py goes on from part"
    assert f"{goes_on} 3" in second and began not in second
    assert began in last and goes_on not in last
    assert "Anything else that is incomplete is a defect" in " ".join(last.split())
    assert goes_on not in first and began not in first, "a.py is whole"


def test_a_change_in_one_piece_says_nothing_of_cuts(monkeypatch):
    (only,) = _prompts(monkeypatch, _new("a.py", "a = 1\n"), 5000)
    assert "goes on in part" not in only and "goes on from part" not in only


def test_a_half_that_is_sent_again_says_it_is_a_half(monkeypatch):
    diff = _new("b.py", "".join(_test(n) for n in range(12)))
    asked = _prompts(monkeypatch, diff, 5000, truncated=True)
    assert len(asked) >= 3 and "was cut again" not in asked[0]
    assert all("was cut again" in x for x in asked[1:])
