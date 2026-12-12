"""`wait --asks`: a control session learns promptly that one of its lanes needs a person
(HYB-question-relay). Fake lanes and a fake control session; no agent, no network."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from ddflow.api import approvals_answer as AA
from ddflow.api import lifecycle as L
from ddflow.config import Config
from ddflow.core import outcome as O
from ddflow.infra.log import EventLog
from ddflow.services import lane_directive
from ddflow.services.lanes import registry


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def project(repo) -> Path:
    (repo / ".ddflow").mkdir(exist_ok=True)
    EventLog(repo, "lead").append("task.added", "ONE", {"title": "ONE", "kind": "task"})
    return repo


def _lane(repo: Path, lane: str, master: str, state: str = registry.ENDED) -> None:
    registry.write(
        registry.Entry(
            lane=lane,
            repo=str(repo),
            master=master,
            holder=lane,
            item="ONE",
            state=state,
            started_at=time.time(),
        )
    )


def _ask(repo: Path, lane: str, text: str = "Which port?", item: str = "") -> str:
    from ddflow.api.approvals_question import approvals_question

    return approvals_question(repo, text, agent=lane, item=item).data["id"]


def _watch(repo: Path, agent: str = "lead", **kw) -> O.Outcome:
    kw = {"timeout_s": 0, "poll_s": 0.05, **({} if "token" in kw else {"asks": "mine"}), **kw}
    return L.wait(repo, agent=agent, **kw)


def test_it_returns_the_moment_a_lane_asks(project):
    _lane(project, "lane-a", "lead")
    got = []
    t = threading.Thread(target=lambda: got.append(_watch(project, timeout_s=20)))
    t.start()
    q = _ask(project, "lane-a")
    t.join(30)
    (out,) = got
    assert out.exit == O.OK and out.data["ready"] == [q]
    assert f"ddflow approvals ask {q}" in out.data["advice"]
    assert "Which port?" not in out.data["advice"], "the lane's words are not in the notice"


def test_the_token_reports_each_ask_once_and_a_second_lane_again(project):
    _lane(project, "lane-a", "lead")
    _lane(project, "lane-b", "lead")
    q = _ask(project, "lane-a")
    first = _watch(project)
    assert first.data["ready"] == [q]
    quiet = _watch(project, token=first.data["wake"]["token"])
    assert quiet.exit == O.NOTHING and quiet.data["ready"] == []
    second = _ask(project, "lane-b")
    assert _watch(project, token=quiet.data["wake"]["token"]).data["ready"] == [second]


def test_mine_is_the_lanes_this_session_started_and_all_is_every_agents(project):
    _lane(project, "lane-a", "somebody-else")
    q = _ask(project, "lane-a")
    assert _watch(project).data["ready"] == []
    assert _watch(project, agent="somebody-else").data["ready"] == [q]
    assert _watch(project, asks="all").data["ready"] == [q]
    assert _watch(project, agent="lane-a", asks="all").data["ready"] == [], "not one's own"


def test_a_lane_whose_entry_was_pruned_is_still_shown(project):
    """Ended lanes' entries are pruned; their open questions must not vanish from the watch."""
    _lane(project, "lane-a", "lead")
    q = _ask(project, "lane-a")
    registry.path(project, "lane-a").unlink()
    assert _watch(project).data["ready"] == [q]


def test_a_subagent_lane_is_routed_by_its_launch_directive(project):
    lead = EventLog(project, "lead")
    lane_directive.record(
        lead, Config.load(project), "s", "worker", "brief", item="ONE", agent_id="handle"
    )
    q = _ask(project, "worker")
    assert _watch(project).data["ready"] == [q]


def test_an_unreadable_lane_entry_shows_the_ask_rather_than_losing_it(project):
    _lane(project, "lane-a", "lead")
    registry.path(project, "lane-a").write_text("{")
    q = _ask(project, "lane-a")
    assert _watch(project).data["ready"] == [q]


def test_an_answer_nobody_is_left_to_read_names_who_resumes_the_lane(project):
    _lane(project, "lane-a", "lead")
    q = _ask(project, "lane-a")
    token = _watch(project).data["wake"]["token"]
    AA.approvals_answer(project, q, text="80")
    out = _watch(project, token=token)
    (row,) = out.data["asks"]
    assert row["id"] == q and row["kind"] == "answered"
    assert "ddflow spawn resume lane-a" in row["next"]
    assert L.wait(project, approval=q, timeout_s=0, agent="lane-a").exit == O.OK
    assert _watch(project, token=token).data["ready"] == [], "the lane read it"


def test_a_stopped_lanes_approval_that_expires_is_reported_to_a_watch_that_knew_it(
    project, monkeypatch
):
    from ddflow.api.lifecycle import wait_asks as WA
    from ddflow.services.ask import engine as E

    _lane(project, "lane-a", "lead")
    asked = E.request(EventLog(project, "lane-a"), Config(), subject="ONE", content="x", text="?")
    token = _watch(project).data["wake"]["token"]
    later = WA.CLOCK.wall() + Config().agent.ask_ttl_s + 60
    monkeypatch.setattr(WA.CLOCK, "wall", lambda: later)
    (row,) = _watch(project, token=token).data["asks"]
    assert (row["id"], row["kind"]) == (asked.id, "expired")


def test_a_fresh_watch_ignores_old_expired_and_answered_asks(project, monkeypatch):
    """B22ab9de6d8: only an unanswered, unexpired ask wakes a watch that never heard of it."""
    from ddflow.api.lifecycle import wait_asks as WA
    from ddflow.services.ask import engine as E

    _lane(project, "lane-a", "lead")
    E.request(EventLog(project, "lane-a"), Config(), subject="ONE", content="x", text="?")
    answered = _ask(project, "lane-a", text="Old question?")
    AA.approvals_answer(project, answered, text="yes")
    later = WA.CLOCK.wall() + Config().agent.ask_ttl_s + 60
    monkeypatch.setattr(WA.CLOCK, "wall", lambda: later)
    assert _watch(project).data["ready"] == [], "an expired approval and an answered question"


def test_an_approval_is_watched_like_a_question(project):
    from ddflow.services.ask import engine as E

    _lane(project, "lane-a", "lead")
    log = EventLog(project, "lane-a")
    asked = E.request(log, Config(), subject="ONE", content="x", text="approve?")
    (row,) = _watch(project).data["asks"]
    assert (row["id"], row["kind"]) == (asked.id, "approval")


@pytest.mark.parametrize(
    "bad", [{"asks": "theirs"}, {"item": "ONE"}, {"token": "nonsense", "asks": "mine"}]
)
def test_a_watch_that_cannot_be_is_refused(project, bad):
    assert _watch(project, **{"asks": "mine", **bad}).exit == O.FAIL


def test_a_launch_directive_still_routes_a_lane_whose_entry_cannot_be_read(project):
    lane_directive.record(
        EventLog(project, "lead"), Config.load(project), "s", "worker", "b", item="ONE",
        agent_id="handle",
    )  # fmt: skip
    _lane(project, "worker", "lead")
    registry.path(project, "worker").write_text("{")
    q = _ask(project, "worker")
    assert _watch(project).data["ready"] == [q]
    assert _watch(project, agent="somebody-else").data["ready"] == [], "not a stranger's"


def test_a_stopped_lanes_question_that_expires_is_reported_not_dropped(project, monkeypatch):
    from ddflow.api.lifecycle import wait_asks as WA

    _lane(project, "lane-a", "lead")
    q = _ask(project, "lane-a", item="ONE")
    token = _watch(project).data["wake"]["token"]
    later = WA.CLOCK.wall() + Config().agent.ask_ttl_s + 60
    monkeypatch.setattr(WA.CLOCK, "wall", lambda: later)
    (row,) = _watch(project, token=token).data["asks"]
    assert (row["id"], row["kind"]) == (q, "expired") and "ask the operator" in row["next"]
    much_later = later + 10 * Config().agent.ask_ttl_s
    monkeypatch.setattr(WA.CLOCK, "wall", lambda: much_later)
    assert _watch(project, token=token).data["ready"] == [q], "no clock retires it for that watch"
    EventLog(project, "lead").append("item.abandoned", "ONE", {"reason": "dropped"})
    assert _watch(project, token=token).data["ready"] == [], "its item is finished"


def test_an_answered_ask_alone_does_not_wake_a_fresh_watch(project):
    """No clock jump: the answered question is the only reason it could have listed."""
    _lane(project, "lane-a", "lead")
    answered = _ask(project, "lane-a", text="Old question?")
    AA.approvals_answer(project, answered, text="yes")
    assert _watch(project).data["ready"] == []


def test_a_report_survives_a_pass_that_did_not_list_it(project, monkeypatch):
    """The follow-up of an ask the watch reported open is owed even when the ask was answered
    while its lane still ran and a later pass (for another ask) did not list it."""
    _lane(project, "lane-a", "lead", state=registry.RUNNING)
    q = _ask(project, "lane-a", text="Which port?")
    token = _watch(project).data["wake"]["token"]
    AA.approvals_answer(project, q, text="80")  # answered while lane-a runs: no follow-up yet
    r = _ask(project, "lane-a", text="Which host?")
    second = _watch(project, token=token)
    assert second.data["ready"] == [r]
    _lane(project, "lane-a", "lead")  # the lane stops without reading the answer
    (row,) = _watch(project, token=second.data["wake"]["token"]).data["asks"]
    assert (row["id"], row["kind"]) == (q, "answered")
