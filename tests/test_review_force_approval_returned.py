"""An approved round past the budget costs its approval only when a review ran
(B-review-force-approval-spent-without-a-review).

The use is spent before any reviewer is asked, so two runs never share it and a killed run keeps it
spent. It is given back in one case: no reviewer gave any reply.
"""

import pytest
from test_empty_delta_forced_approval import _answer_force_request
from test_review_force_approval import _setup, _spend_the_budget

import ddflow.api.review as api
from ddflow.api.review import run
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.approvals import consume as CN

DEAD = "#!/bin/sh\ncat > /dev/null\necho 'connection refused' >&2\nexit 1\n"
BABBLE = "#!/bin/sh\ncat > /dev/null\necho 'I looked at it and it is fine'\n"


@pytest.fixture(autouse=True)
def _every_review_is_a_full_round(monkeypatch):
    monkeypatch.setenv("DDFLOW_REVIEW_DELTA_DEFAULT", "0")


def _row(repo, ask_id: str) -> dict:
    return asks_of(fold(EventLog(repo, "probe").read_all(), strict=False))[ask_id]


def _forced(repo, approval: str, **kw):
    return api.review(
        repo, gate="critic", item="T1", force=True, reason="one more", agent="bot",
        approval=approval, **kw,
    )  # fmt: skip


def _approved(repo, tmp_path) -> tuple[str, object, str]:
    """(an approved request, the reviewer's file, the text of a reviewer that answers)."""
    _setup(repo, tmp_path)
    _spend_the_budget(repo)
    cli = tmp_path / "fake-reviewer"
    return _answer_force_request(repo, _forced(repo, "request")), cli, cli.read_text()


def test_a_round_no_reviewer_answered_gives_the_approval_back(repo, tmp_path):
    ask_id, cli, answers = _approved(repo, tmp_path)
    cli.write_text(DEAD)
    out = _forced(repo, ask_id)
    assert out.data["outcome"] == "unavailable" and ask_id in out.data["text"], out.data
    assert _row(repo, ask_id)["used"] == 0
    cli.write_text(answers)
    assert _forced(repo, ask_id).data["outcome"] == "failed", "the same approval, one real round"
    assert _row(repo, ask_id)["used"] == 1
    assert (
        "is spent" in _forced(repo, ask_id).reason or "other state" in _forced(repo, ask_id).reason
    )


def test_a_reply_that_is_no_review_keeps_it_spent(repo, tmp_path):
    ask_id, cli, _answers = _approved(repo, tmp_path)
    cli.write_text(BABBLE)
    assert _forced(repo, ask_id).data["outcome"] == "unavailable"
    assert _row(repo, ask_id)["used"] == 1


def test_a_reply_another_gate_already_has_keeps_it_spent(repo, tmp_path, monkeypatch):
    ask_id, _cli, _answers = _approved(repo, tmp_path)

    def taken(res, it, gate, say):
        res.status, res.findings, res.reviewed, res.chunks_reviewed = run.RV.UNAVAILABLE, [], [], 0
        res.reason = "its reply went to another gate already"
        return res

    monkeypatch.setattr(run.LENS, "own_answer", taken)
    assert _forced(repo, ask_id).data["outcome"] == "unavailable"
    assert _row(repo, ask_id)["used"] == 1


def test_it_is_spent_while_the_reviewer_is_asked_and_stays_so_when_the_run_dies(
    repo, tmp_path, monkeypatch
):
    ask_id, _cli, _answers = _approved(repo, tmp_path)
    during = []

    def dies(*_a, **_k):
        during.append(_row(repo, ask_id)["used"])
        raise RuntimeError("killed")

    monkeypatch.setattr(run.RV, "review", dies)
    with pytest.raises(RuntimeError):
        _forced(repo, ask_id)
    assert during == [1] and _row(repo, ask_id)["used"] == 1


def test_a_diff_with_nothing_to_review_gives_it_back(repo, tmp_path):
    ask_id, _cli, _answers = _approved(repo, tmp_path)
    assert _forced(repo, ask_id, exclude="*").data["outcome"] == "unavailable"
    assert _row(repo, ask_id)["used"] == 0


def test_only_who_spent_it_gives_it_back_and_only_once(repo, tmp_path):
    ask_id, _cli, _answers = _approved(repo, tmp_path)
    assert not CN.give_back(EventLog(repo, "bot"), ask_id, why="never spent")
    assert _forced(repo, ask_id).data["outcome"] == "failed"
    assert not CN.give_back(EventLog(repo, "other"), ask_id, why="not mine")
    at = _row(repo, ask_id)["consumed"][-1]["at"]
    log = EventLog(repo, "other")
    log.append("ask.returned", ask_id, {"id": ask_id, "by": "other", "spent_at": at, "why": "x"})
    log.append("ask.returned", ask_id, {"id": ask_id, "by": "bot", "spent_at": "", "why": "x"})
    assert _row(repo, ask_id)["used"] == 1
