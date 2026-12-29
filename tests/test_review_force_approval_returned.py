"""An approved round past the budget costs its approval only when a review ran
(B-review-force-approval-spent-without-a-review).

The use is spent before any reviewer is asked, so two runs never share it and a killed run keeps it
spent. It is given back in one case: no reviewer gave any reply.
"""

from types import SimpleNamespace

import pytest
from test_empty_delta_forced_approval import _answer_force_request
from test_review_force_approval import _setup, _spend_the_budget

import ddflow.api.review as api
from ddflow.adapters.http import HttpStatusError
from ddflow.api.review import run, scope
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.approvals import consume as CN
from ddflow.services.review import engine


def _post_answering(status: int):
    def post(*_a, **_k):
        if status != 200:
            raise HttpStatusError(status, {}, b"usage limit", "refused")
        return SimpleNamespace(body=b'{"id": "r1", "choices": [{"message": {"content": ""}}]}')

    return post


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
    again = _forced(repo, ask_id)
    assert again.exit == 3 and "refusing" in again.reason, again.reason
    assert _row(repo, ask_id)["used"] == 1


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


def _uses(monkeypatch) -> list:
    """The (canon, use) of every approval spent from here on."""
    real, got = CN.spend, []

    def spend(log, canon, ask_id, **kw):
        d = real(log, canon, ask_id, **kw)
        got.append((canon, d.use))
        return d

    monkeypatch.setattr(CN, "spend", spend)
    return got


def _returns(repo) -> int:
    return sum(e.kind == "ask.returned" for e in EventLog(repo, "probe").read_all())


def test_a_use_is_given_back_once_and_never_for_a_later_one(repo, tmp_path, monkeypatch):
    """The first run's give-back, late or repeated, cannot touch the use a second run has now."""
    ask_id, cli, answers = _approved(repo, tmp_path)
    uses = _uses(monkeypatch)
    cli.write_text(DEAD)
    _forced(repo, ask_id)
    log, (_canon, first) = EventLog(repo, "bot"), uses[0]
    assert (_row(repo, ask_id)["used"], _returns(repo)) == (0, 1)
    assert not CN.give_back(log, ask_id, first, why="twice") and _returns(repo) == 1
    cli.write_text(answers)
    _forced(repo, ask_id)
    assert not CN.give_back(log, ask_id, first, why="late") and _returns(repo) == 1
    log.append("ask.returned", ask_id, {"id": ask_id, "use": first, "why": "replayed"})
    assert _row(repo, ask_id)["used"] == 1


def test_another_agent_or_an_unnamed_use_gives_nothing_back(repo, tmp_path, monkeypatch):
    ask_id, _cli, _answers = _approved(repo, tmp_path)
    uses = _uses(monkeypatch)
    _forced(repo, ask_id)
    use, other, own = uses[0][1], EventLog(repo, "other"), EventLog(repo, "bot")
    assert use and not CN.give_back(other, ask_id, use, why="not mine")
    assert not CN.give_back(own, ask_id, "", why="which?")
    other.append("ask.returned", ask_id, {"id": ask_id, "use": use, "why": "x"})
    own.append("ask.returned", ask_id, {"id": ask_id, "use": "", "why": "x"})
    assert _row(repo, ask_id)["used"] == 1


def test_the_time_to_use_it_runs_on(repo, tmp_path, monkeypatch):
    ask_id, cli, _answers = _approved(repo, tmp_path)
    uses, before = _uses(monkeypatch), _row(repo, ask_id)
    cli.write_text(DEAD)
    _forced(repo, ask_id)
    row, log = _row(repo, ask_id), EventLog(repo, "bot")
    times = ("answered_at", "expires_at", "use_ttl_s")
    assert [row[k] for k in times] == [before[k] for k in times] and row["use_ttl_s"] > 0
    answered = CN.clock.epoch(row["answered_at"], default=0.0)
    assert CN.check(log, uses[0][0], ask_id, now=answered + row["use_ttl_s"]).ok
    late = CN.check(log, uses[0][0], ask_id, now=answered + row["use_ttl_s"] + 1)
    assert not late.ok and "ago" in late.message


@pytest.mark.parametrize("reply", ["  \n", "FINDING HIGH x.py:1"], ids=["blank", "cut short"])
def test_a_blank_or_broken_reply_is_a_reply(repo, tmp_path, monkeypatch, reply):
    ask_id, cli, _answers = _approved(repo, tmp_path)
    cli.write_text(f"#!/bin/sh\ncat > /dev/null\nprintf '{reply}'\n")
    _forced(repo, ask_id)
    assert _row(repo, ask_id)["used"] == 1


def test_a_diff_that_cannot_be_made_gives_it_back(repo, tmp_path, monkeypatch):
    ask_id, _cli, _answers = _approved(repo, tmp_path)
    monkeypatch.setattr(scope, "_pick_diff", lambda *_a: ("", "x", "git could not say"))
    out = _forced(repo, ask_id)
    assert "git could not say" in out.reason and _row(repo, ask_id)["used"] == 0


def test_an_answer_thrown_away_is_an_answer(repo, tmp_path, monkeypatch):
    """The command edited the tree it reviewed: its reply is refused, and it did review."""
    ask_id, _cli, _answers = _approved(repo, tmp_path)
    monkeypatch.setattr(engine, "_tool_moved", lambda *_a: "it changed the tree")
    assert _forced(repo, ask_id).data["outcome"] == "unavailable"
    assert _row(repo, ask_id)["used"] == 1


@pytest.mark.parametrize(
    ("status", "used"), [(200, 1), (429, 0), (0, 0)], ids=["blank answer", "limit", "unreachable"]
)
def test_over_http_an_answer_counts_and_a_refusal_does_not(
    repo, tmp_path, monkeypatch, status, used
):
    """A server's blank completion was an answer; its 429 (what cost two approvals) was not."""
    ask_id, _cli, _answers = _approved(repo, tmp_path)
    config = repo / ".ddflow" / "config.toml"
    text = config.read_text()
    config.write_text(
        text[: text.index("[[reviewer]]")] + '[[reviewer]]\nname = "web"\nkind = "openai"\n'
        'base_url = "http://127.0.0.1:9/v1"\nmodel = "gemini-2.5-pro"\ngates = ["critic"]\n'
    )
    if status:  # else the real client, at a port nothing listens on
        monkeypatch.setattr(engine, "_post", _post_answering(status))
    assert _forced(repo, ask_id).data["outcome"] == "unavailable"
    assert _row(repo, ask_id)["used"] == used


@pytest.mark.parametrize("ends", ["exit 1", "sleep 60"], ids=["with an error", "at the time limit"])
def test_a_command_that_answered_and_then_failed_did_answer(repo, tmp_path, ends):
    ask_id, cli, _answers = _approved(repo, tmp_path)
    config = repo / ".ddflow" / "config.toml"
    config.write_text(
        config.read_text().replace('kind = "command"', 'kind = "command"\ntimeout_s = 3')
    )
    cli.write_text(f"#!/bin/sh\ncat > /dev/null\necho 'FINDING HIGH x.py:1'\n{ends}\n")
    assert _forced(repo, ask_id).data["outcome"] == "unavailable"
    assert _row(repo, ask_id)["used"] == 1


def test_a_return_written_by_hand_buys_no_second_review(repo, tmp_path, monkeypatch):
    """The id of a use can be read in the log. An approval is for one numbered round, so once that
    round is on record a use given back wrongly is worth nothing."""
    ask_id, _cli, _answers = _approved(repo, tmp_path)
    uses, seen = _uses(monkeypatch), tmp_path / "seen.txt"
    before = seen.read_text()
    _forced(repo, ask_id)
    asked = seen.read_text()
    assert asked != before, "one real review"
    EventLog(repo, "bot").append(
        "ask.returned", ask_id, {"id": ask_id, "use": uses[0][1], "why": "by hand"}
    )
    assert _row(repo, ask_id)["used"] == 0
    again = _forced(repo, ask_id)
    assert again.exit == 3 and "of other state" in again.reason, again.reason
    assert seen.read_text() == asked, "no reviewer was asked again"


def test_a_run_that_did_not_spend_a_use_cannot_give_it_back(repo, tmp_path, monkeypatch):
    """Another process of the same agent, with the id read from the log."""
    ask_id, _cli, _answers = _approved(repo, tmp_path)
    uses = _uses(monkeypatch)
    _forced(repo, ask_id)
    monkeypatch.setattr(CN, "_SPENT_HERE", set())
    assert not CN.give_back(EventLog(repo, "bot"), ask_id, uses[0][1], why="read in the log")
    assert _row(repo, ask_id)["used"] == 1 and _returns(repo) == 0
