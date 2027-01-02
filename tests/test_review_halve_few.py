"""A few pieces that were cut off are always halved once (Bcdd1c57842).

1 of 3 pieces answered, 2 cut off: the share of `[review].retry_min_answered`, measured on rounds with
75 of 96 pieces lost, stopped the one retry that helps."""

from __future__ import annotations

import pytest

from ddflow.services import review as RV

OK = ("STATUS: NO FINDINGS", "")
CUT = ("", f"{RV.TRUNCATED} the model consumed all 32000 tokens")
SIZE = 900


def _files(n: int, functions: int = 8) -> str:
    """``n`` files, each about one piece of `SIZE`; halving one gives three parts, cut at functions."""
    body = "".join(f"+def f_{k}():\n+    return {'x' * 60!r}\n+\n+\n" for k in range(functions))
    return "".join(
        f"diff --git a/f{i}.py b/f{i}.py\n--- a/f{i}.py\n+++ b/f{i}.py\n"
        f"@@ -0,0 +1,{functions * 4} @@\n{body}"
        for i in range(n)
    )


@pytest.fixture
def model(monkeypatch):
    """Plays the model: ``answer(user, n)`` for the n-th request; keeps every request."""

    class Model:
        def __init__(self) -> None:
            self.asked: list[str] = []
            self.answer = lambda _user, _n: OK

    got = Model()

    def chat(_rev, _system, user, *_a):
        got.asked.append(user)
        return got.answer(user, len(got.asked))

    monkeypatch.setattr(RV, "_chat", chat)
    return got


def _review(pieces: int, *, hedge: int = 1, **entry) -> RV.ReviewResult:
    rev = RV.Reviewer(
        name="r", base_url="http://unused/v1", model="m", max_chunk_chars=SIZE, hedge=hedge,
        max_concurrency=1, **entry,
    )  # fmt: skip
    res = RV.review(rev, _files(pieces), "i", retry_min_answered=0.5, split_rounds=3)
    assert res.chunks_total == pieces
    return res


def _first(n: int, then):
    """Answer the first piece, cut the others off; ``then`` answers what comes after ``n``."""
    return lambda user, k: (OK if k == 1 else CUT) if k <= n else then(user, k)


@pytest.mark.parametrize("pieces", [3, 7, 9], ids=["2 lost", "6 lost", "8 lost"])
def test_up_to_eight_lost_pieces_are_halved_whatever_was_answered(model, pieces):
    model.answer = _first(pieces, lambda _u, _k: OK)
    res = _review(pieces)
    assert res.status == RV.REVIEWED and res.chunks_reviewed == pieces
    assert 2 * (pieces - 1) <= len(model.asked) - pieces <= 24


def test_above_the_limit_the_share_decides_as_before(model):
    model.answer = _first(10, lambda _u, _k: OK)
    res = _review(10)
    assert len(model.asked) == 10 and res.status == RV.PARTIAL
    assert all("not retried" in u["reason"] for u in res.unreviewed)


@pytest.mark.parametrize(("limit", "extra"), [(1, 0), (0, 0), (2, 4)])
def test_the_limit_is_the_reviewers_own(model, limit, extra):
    model.answer = _first(3, lambda _u, _k: OK)
    _review(3, halve_up_to=limit)
    assert len(model.asked) - 3 == extra
    assert RV.Reviewer(name="x").halve_up_to == 8


def test_a_piece_is_halved_once_and_without_copies(model):
    """Each half is cut off again: no second round, and one request a half, whatever ``hedge`` is."""
    model.answer = lambda _u, k: OK if k == 1 else CUT
    res = _review(3, hedge=2)
    halves = [u for u in model.asked if "was cut again to fit" in u]
    assert len(halves) == len(set(halves)) == 4
    assert res.status == RV.PARTIAL and res.reviewed == [1]


def test_no_round_makes_more_than_24_extra_requests(model, monkeypatch):
    """A piece can fall into more than three parts; then the last ones are left as they are."""
    real = RV.split_diff
    monkeypatch.setattr(
        RV, "split_diff",
        lambda diff, size: real(diff, size if size >= SIZE else size // 3),
    )  # fmt: skip
    model.answer = _first(9, lambda _u, _k: OK)
    res = _review(9)
    assert 0 < len(model.asked) - 9 <= 24
    assert res.status == RV.PARTIAL and 1 < res.chunks_reviewed < 9
    assert any("requests of this retry are used up" in u["reason"] for u in res.unreviewed)


def test_a_half_that_stays_cut_off_leaves_its_piece_unreviewed(model):
    model.answer = _first(3, lambda _u, k: CUT if k == 4 else OK)
    res = _review(3)
    assert res.status == RV.PARTIAL and res.reviewed == [1, 3]
    [lost] = res.unreviewed
    assert lost["chunk"] == 2 and "1 reviewed; the rest is unreviewed" in lost["reason"]


def test_the_total_time_of_the_reviewer_bounds_it_too(model, monkeypatch):
    model.answer = _first(3, lambda _u, _k: OK)
    now = [1000.0]
    monkeypatch.setattr("ddflow.services.review.runner_race.CLOCK.wall", lambda: now[0], raising=False)  # fmt: skip
    monkeypatch.setattr("ddflow.services.review.runner.time.time", lambda: 0.0)
    res = _review(3, total_budget_s=500)
    assert not model.asked and res.status == RV.UNAVAILABLE


def test_every_extra_request_is_on_the_record_like_any_other(model):
    """What a paid reviewer was asked is counted from there."""
    model.answer = _first(3, lambda _u, _k: OK)
    res = _review(3)
    assert len(res.origin["questions"]) == len(model.asked) == 7
