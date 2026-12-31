"""A review that several reviewers completed is as independent as its weakest piece
(B-review-independence-by-piece).

One outside reviewer that did 1 piece of 9 gave its family to a round whose other 8 pieces the
author's own family had reviewed, in the record and again when the item was completed."""

from __future__ import annotations

import pytest
from test_gates import item

from ddflow.api.review.records import _reviewer_families_of, _reviewer_panel_of
from ddflow.api.review.tier import _tier_evidence
from ddflow.core.model import fold
from ddflow.services import gates as G
from ddflow.services import review as RV
from ddflow.services.gates import reviewers as GR
from ddflow.services.review import retry as RT
from ddflow.services.review.runner import merge_rerun

AUTHOR = "claude-opus-5"
OUTSIDE = ("kimi", "kimi-k3", "moonshot")
SIBLING = ("sonnet", "claude-sonnet-5", "anthropic")
OWN = ("opus", "claude-opus-5", "anthropic")
THIRD = ("grok", "grok-4.7", "xai")


def _result(who: tuple[str, str, str], reviewed: list[int], total: int) -> RV.ReviewResult:
    name, model, family = who
    lost = [n for n in range(1, total + 1) if n not in reviewed]
    return RV.ReviewResult(
        reviewer=name, model=model, family=family, chunks_total=total,
        status=RV.PARTIAL if lost else RV.REVIEWED, chunks_reviewed=len(reviewed),
        reviewed=list(reviewed), diff_sha="d", max_chunk_chars=5000,
        unreviewed=[{"chunk": n, "files": [f"f{n}.py"], "reason": "TRUNCATED"} for n in lost],
    )  # fmt: skip


def _round(first, own: list[int], second, total: int = 9) -> RV.ReviewResult:
    """``first`` reviewed the pieces ``own``, ``second`` all the others."""
    res = _result(first, own, total)
    left = total - len(own)
    if left:
        RT.fold(res, _result(second, list(range(1, left + 1)), left))
    assert res.status == RV.REVIEWED and res.chunks_reviewed == total
    return res


def _evidence(*results) -> dict:
    """What the gate's record says of who reviewed, as `_record_review` writes it."""
    first = results[0]
    return {
        "reviewer": first.reviewer, "model": first.model, "family": first.family,
        "reviewer_families": _reviewer_families_of(results),
        "reviewer_panel": _reviewer_panel_of(results, lambda _name: ""),
    }  # fmt: skip


@pytest.fixture
def judged(repo, log, cfg):
    """(tier in the record, tier at completion) of a critic gate with these results."""
    gates = G.load_gates(repo, cfg)
    cfg.agent.family = AUTHOR

    def judge(*results, author: str = AUTHOR) -> tuple[str, str]:
        item(log)
        G.record(log, cfg, "T1", "critic", "passed", evidence=_evidence(*results), gates=gates)
        st = fold(log.read_all())
        noted = _tier_evidence(st, cfg, "", results[0], list(results))["independence_tier"]
        return noted, GR.independence_tier(st, cfg, "T1", author)[0]

    return judge


@pytest.mark.parametrize(
    ("first", "own", "second", "tier"),
    [
        (OUTSIDE, [9], SIBLING, "model"),
        (OUTSIDE, [9], OWN, "none"),
        (SIBLING, [1, 2, 3, 4, 5, 6, 7, 8], OUTSIDE, "model"),
        (OUTSIDE, [1, 2, 3], THIRD, "family"),
        (SIBLING, [1, 2, 3], ("router", "claude-sonnet-5", "moonshot"), "model"),
        (OUTSIDE, [1, 2, 3, 4, 5, 6, 7, 8, 9], THIRD, "family"),
        (SIBLING, [], OUTSIDE, "family"),
    ],
    ids=[
        "1 of 9 outside",
        "the author's own",
        "8 of 9 sibling",
        "both outside",
        "one name, two families",
        "alone",
        "none",
    ],
)
def test_the_weakest_piece_decides(judged, first, own, second, tier):
    assert judged(_round(first, own, second)) == (tier, tier)


def test_every_family_that_served_a_piece_is_listed():
    res = _round(OUTSIDE, [9], SIBLING)
    ev = _evidence(res)
    assert ev["reviewer_families"] == ["anthropic", "moonshot"]
    [member] = ev["reviewer_panel"]
    assert [(p["reviewer"], p["model"], p["family"], p["chunks"]) for p in member["pieces"]] == [
        ("kimi", "kimi-k3", "moonshot", [9]),
        ("sonnet", "claude-sonnet-5", "anthropic", [1, 2, 3, 4, 5, 6, 7, 8]),
    ]


def test_a_round_of_one_reviewer_is_recorded_as_before():
    ev = _evidence(_round(OUTSIDE, list(range(1, 10)), THIRD))
    assert ev["reviewer_families"] == ["moonshot"]
    assert ev["reviewer_panel"] == [
        {"reviewer": "kimi", "family": "moonshot", "reviewer_digest": ""}
    ]


def test_another_reviewer_that_did_all_of_it_still_counts(judged):
    mixed, whole = _round(OUTSIDE, [9], SIBLING), _round(THIRD, list(range(1, 10)), THIRD)
    assert judged(mixed, whole) == ("family", "family")


@pytest.mark.parametrize(
    ("second", "tier"), [(None, "none"), (THIRD, "family")], ids=["one round", "and a whole one"]
)
def test_an_unknown_author_needs_a_family_that_is_surely_outside(judged, second, tier):
    """Two families in one round prove nothing: either may be the author's for its pieces."""
    results = [_round(OUTSIDE, [9], SIBLING)]
    if second:
        results.append(_round(second, list(range(1, 10)), second))
    assert judged(*results, author="")[1] == tier


def test_an_unapproved_reviewer_of_some_pieces_does_not_count(repo, log, cfg):
    log.append("reviewer.configured", "grok", {"digest": "d-tool", "kind": "openai"})
    item(log)
    ev = _evidence(_round(OUTSIDE, [9], THIRD))
    ev["reviewer_panel"] = _reviewer_panel_of(
        [_round(OUTSIDE, [9], THIRD)], lambda name: "d-tool" if name == "grok" else ""
    )
    G.record(log, cfg, "T1", "critic", "passed", evidence=ev, gates=G.load_gates(repo, cfg))
    assert GR.independence_tier(fold(log.read_all()), cfg, "T1", AUTHOR)[0] == "none"


def test_a_rerun_of_one_piece_keeps_who_did_the_others():
    prior = _round(OUTSIDE, [9], SIBLING).evidence()
    again = _result(OUTSIDE, [1], 9)
    again.requested, again.unreviewed = [1], []
    assert merge_rerun(prior, again) == ""
    assert [(p["reviewer"], p["chunks"]) for p in RT.suppliers(again)] == [
        ("kimi", [1, 9]),
        ("sonnet", [2, 3, 4, 5, 6, 7, 8]),
    ]
