"""`ddflow review --approval request` files a request or says that none is needed; it never reviews
(B3951094067).

The one command that files a `review.force` request ran the reviewers whenever the round turned out
to need no approval: it was free, or within the budget.
"""

import pytest
from test_review_fix_round import _commit, _ev, _review, _setup

from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog


def _asked(repo):
    """`_review` as the agent that asks for an approval."""
    return lambda **kw: _review(
        repo, agent="bot", reason="one more", approval="request", **{"force": True, **kw}
    )


def _requests(repo) -> list[str]:
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    return [row["verb"] for row in asks_of(state).values()]


def _runs(repo) -> list[str]:
    """What the log has of the gate's reviews: begun, and how they ended. (`gate.out_of_order`, a note
    every call may leave, is neither.)"""
    seen = [e for e in EventLog(repo, "probe").read_all() if e.data.get("gate") == "critic"]
    return [e.kind for e in seen if e.kind != "gate.out_of_order"]


def _nothing_ran(repo, prompts, out, before: tuple[int, list[str]]) -> None:
    assert (len(list(prompts.iterdir())), _runs(repo)) == before, "a reviewer was asked"
    assert out.exit == 2 and _requests(repo) == [], out.reason
    assert "needs no approval" in out.reason and "`ddflow review T1 --gate critic" in out.reason


@pytest.mark.parametrize("delta", [False, True], ids=["plain", "with --delta"])
def test_a_free_round_is_not_run_by_asking_for_an_approval(repo, tmp_path, delta):
    prompts = _setup(repo, tmp_path, "[review]\nmax_rounds = 1\n")
    _review(repo)
    _commit(repo, "x.py", "x = 2\ny = 2\n")
    before = len(list(prompts.iterdir())), _runs(repo)
    out = _asked(repo)(delta=delta)
    _nothing_ran(repo, prompts, out, before)
    assert ("--delta`" in out.reason) is delta, out.reason
    done = _review(repo, delta=delta)  # the command it named
    assert done.exit == 0 and _ev(repo)["fix_round"] is True, done.reason


def test_a_round_within_the_budget_is_not_run_by_it(repo, tmp_path):
    prompts = _setup(repo, tmp_path, "[review]\nmax_rounds = 3\n")
    _nothing_ran(repo, prompts, _asked(repo)(), (0, _runs(repo)))
    _nothing_ran(repo, prompts, _asked(repo)(force=False), (0, _runs(repo)))


def test_one_chunk_again_is_not_run_by_it(repo, tmp_path):
    prompts = _setup(repo, tmp_path, "[review]\nmax_rounds = 1\n")
    _review(repo)
    before = len(list(prompts.iterdir())), _runs(repo)
    _nothing_ran(repo, prompts, _asked(repo)(chunks=[1], force=False), before)


def test_a_round_that_needs_one_files_the_request(repo, tmp_path):
    prompts = _setup(repo, tmp_path, "[review]\nmax_rounds = 1\n")
    _review(repo)
    _commit(repo, "z.py", "z = 1\n")
    before = len(list(prompts.iterdir()))
    out = _asked(repo)()
    assert out.exit == 3 and _requests(repo) == ["review.force"], out.reason
    assert len(list(prompts.iterdir())) == before
