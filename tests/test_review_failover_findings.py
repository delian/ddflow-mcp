"""What a reviewer found before it failed is not lost when the next one answers
(B-review-findings-lost-on-failover)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from review_delta_support import _ev, _record, _review, _setup
from test_review_failover_gate import _run, cfg, rev

from ddflow.services import review as RV


def _finding(text: str, who: str = "", chunk: int = 1) -> RV.Finding:
    digest = RV.finding_digest("HIGH", "x.py:1", "x.py:1", text)
    return RV.Finding("HIGH", "x.py:1", text, "x.py:1", chunk=chunk, digest=digest, reviewer=who)


def _result(r, status: int, *texts: str, reason: str = "") -> RV.ReviewResult:
    return RV.ReviewResult(
        reviewer=r.name, model="m", family=r.family, status=status, reason=reason,
        findings=[_finding(t, r.name) for t in texts],
    )  # fmt: skip


def _answers(tmp_path, *said: tuple[int, tuple[str, ...]]):
    """The one result of a chain of reviewers a, b, ... that give ``said``."""
    revs = [rev(name) for name in "abc"[: len(said)]]
    plan = {r.name: _result(r, s, *t, reason="timeout" if s else "") for r, (s, t) in zip(revs, said, strict=True)}  # fmt: skip
    pairs, ev = _run(revs, "critic", cfg(default=list(plan)), tmp_path, lambda r: plan[r.name], lambda _s: None)  # fmt: skip
    [(_r, res)] = pairs
    return res, ev["failover"]


def test_a_finding_of_the_reviewer_that_failed_comes_with_the_answer_of_the_next(tmp_path):
    res, chain = _answers(tmp_path, (RV.UNAVAILABLE, ("lost",)), (RV.REVIEWED, ()))
    assert res.status == RV.REVIEWED and res.reviewer == "b"
    assert [(f.detail, f.reviewer) for f in res.findings] == [("lost", "a")]
    assert [a.get("findings") for a in chain["attempts"]] == [1, None]


def test_every_failed_attempt_counts_and_a_claim_made_twice_is_one(tmp_path):
    failed, reviewed = RV.UNAVAILABLE, RV.REVIEWED
    res, _chain = _answers(tmp_path, (failed, ("one", "both")), (failed, ("two",)), (reviewed, ("both", "own")))  # fmt: skip
    assert sorted((f.detail, f.reviewer) for f in res.findings) == [
        ("both", "c"),
        ("one", "a"),
        ("own", "c"),
        ("two", "b"),
    ]


def test_when_nobody_answers_the_findings_stay_with_the_failure(tmp_path):
    res, _chain = _answers(tmp_path, (RV.UNAVAILABLE, ("lost",)), (RV.UNAVAILABLE, ()))
    assert res.status == RV.UNAVAILABLE
    assert [(f.detail, f.reviewer) for f in res.findings] == [("lost", "a")]


def test_a_chain_without_a_loss_is_recorded_as_before(tmp_path):
    res, chain = _answers(tmp_path, (RV.UNAVAILABLE, ()), (RV.REVIEWED, ("own",)))
    assert [f.detail for f in res.findings] == ["own"]
    assert all("findings" not in a for a in chain["attempts"])


@pytest.fixture
def gate(repo, tmp_path, monkeypatch):
    """The critic gate with a chain of two reviewers, ``a`` before ``b``, that say what is told."""
    _setup(repo, tmp_path, '[review]\npriority_default = ["a", "b"]\nfailover_retries = 0\n')

    def run(first: tuple[int, tuple[str, ...]], second: tuple[int, tuple[str, ...]]):
        said = {"a": first, "b": second}
        two = [RV.Reviewer(name=n, family=f, model=m, gates=["critic"]) for n, f, m in
               (("a", "xai", "grok-4.7"), ("b", "google", "gemini-2.5-pro"))]  # fmt: skip
        monkeypatch.setattr(RV, "load_reviewers", lambda _repo: two)

        def review(r, *_a, **_kw):
            status, texts = said[r.name]
            res = _result(r, status, *texts, reason="timeout" if status else "")
            res.model, res.chunks_total, res.chunks_reviewed = r.model, 1, int(not status)
            return res

        monkeypatch.setattr(RV, "review", review)
        return _review(repo)

    return run


def test_the_gate_does_not_pass_over_it(repo, gate):
    out = gate((RV.UNAVAILABLE, ("lost",)), (RV.REVIEWED, ()))
    assert out.data["outcome"] == "failed", out.reason
    [found] = _ev(repo)["chunk_findings"]
    assert (found["detail"], found["reviewer"]) == ("lost", "a")


def test_the_record_of_a_gate_nobody_answered_holds_it(repo, gate):
    out = gate((RV.UNAVAILABLE, ("lost",)), (RV.UNAVAILABLE, ()))
    assert out.data["outcome"] == "unavailable"
    assert _record(repo).outcome == "unavailable"
    assert [f["detail"] for f in _ev(repo)["chunk_findings"]] == ["lost"]
