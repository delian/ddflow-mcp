"""`ddflow approvals relay` leaves no waiting request out and closes none by age that a person can
still answer (B-relay-drops-waiting-requests, study "questions" of 2026-12-31)."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from _templates import installed_project
from conftest import run_cli

from ddflow.adapters.proc import current_pid
from ddflow.api import approvals_relay as AR
from ddflow.api import lifecycle
from ddflow.core import outcome
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog, _eventlog
from ddflow.services import waits as WT
from ddflow.services.approvals import relay as RL
from ddflow.services.ask import engine as E

CMD = E.Command("fixture.inspect", "prompt", 1)
HOUR = 3600


def _ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def _write(repo, who: str, ask_id: str, data: dict, age: float = 0) -> None:
    """The request as if it had been filed ``age`` seconds ago."""
    with pytest.MonkeyPatch.context() as then:
        then.setattr(_eventlog, "utcnow", lambda: _ago(age))
        EventLog(repo, who).append("ask.requested", ask_id, {**data, "id": ask_id})


def _ask(repo, who: str, name: str, *, age: float = 0, kind: str = "approval", ttl: float = 86400):
    """One request of ``who``, filed ``age`` seconds ago, which may be answered for ``ttl``."""
    data = {
        "type": kind, "text": f"decide {name} please", "digest": E.digest_of(name),
        "expires_at": _ago(age - ttl), "subject": f"fixture.inspect:{name}", "min_level": 1,
    }  # fmt: skip
    if kind == "approval":
        data |= {"verb": "fixture.inspect", "tier": "prompt", "uses": 1}
    _write(repo, who, f"Q{name}", data, age)
    return f"Q{name}"


def _state(repo, ask_id: str) -> str:
    return asks_of(fold(EventLog(repo, "x").read_all(), strict=False))[ask_id]["state"]


def _relay(repo, **kw):
    out = AR.approvals_relay(repo, agent="control", **kw)
    assert out.exit in (outcome.OK, outcome.NOTHING), out.reason
    return out.data


def _shown(data) -> list[str]:
    return [i for d in data["dialogs"] for i in d["ids"]]


@pytest.fixture
def lane(repo):
    """A lane that holds a live lease."""
    installed_project(repo, ["task", "add", "T1", "--title", "a thing", "--globs", "a.py"])
    assert lifecycle.claim(repo, "T1", agent="lane-a", no_worktree=True).exit == 0
    return "lane-a"


def test_every_waiting_request_is_in_exactly_one_dialog(repo):
    asked = [_ask(repo, f"w{i % 3}", f"n{i}", age=100 - i) for i in range(17)]
    data = _relay(repo)
    assert sorted(_shown(data)) == sorted(asked) and len(set(_shown(data))) == 17
    assert [len(d["ids"]) for d in data["dialogs"]] == [4, 4, 4, 4, 1]
    assert all(len(d["input"]["questions"]) == len(d["ids"]) for d in data["dialogs"])
    first = data["dialogs"][0]
    assert (data["ids"], data["input"], data["more"]) == (first["ids"], first["input"], 13)
    assert all(data["text"].count(f"decide n{i} please") == 1 for i in range(17))


def test_a_smaller_limit_makes_more_dialogs(repo):
    for i in range(3):
        _ask(repo, "w", f"n{i}")
    assert [len(d["ids"]) for d in _relay(repo, limit=2)["dialogs"]] == [2, 1]


def test_what_does_not_fit_is_named_with_its_first_words(repo, monkeypatch):
    monkeypatch.setattr(RL, "RELAY_CHARS", 1)
    asked = [_ask(repo, "w", f"n{i}", age=100 - i) for i in range(10)]
    data = _relay(repo)
    assert _shown(data) == asked[:4], "one dialog is always printed"
    assert [b["id"] for b in data["beyond"]] == asked[4:]
    assert all(f"{i} (w): decide" in data["text"] for i in asked[4:])


def test_the_bound_counts_what_is_printed(repo, monkeypatch):
    for i in range(12):
        _ask(repo, "w", f"n{i}", age=100 - i)
    whole = _relay(repo)
    one = len(json.dumps(whole["dialogs"][0]["input"], indent=2, ensure_ascii=False))
    monkeypatch.setattr(RL, "RELAY_CHARS", int(one * 2.5))
    data = _relay(repo)
    assert len(data["dialogs"]) == 2 and len(data["beyond"]) == 4


def test_age_never_closes_a_question(repo):
    q = _ask(repo, "gone", "old", age=7 * HOUR, kind="question")
    data = _relay(repo)
    assert _state(repo, q) == "pending" and q in _shown(data) and data["withdrawn"] == []


def test_an_old_approval_is_closed_only_when_its_lane_is_gone(repo, lane):
    mine = _ask(repo, lane, "mine", age=7 * HOUR)
    left = _ask(repo, "gone", "left", age=7 * HOUR)
    data = _relay(repo)
    assert _state(repo, mine) == "pending" and mine in _shown(data)
    assert _state(repo, left) == "expired"
    line = next(x for x in data["text"].splitlines() if x.startswith(left))
    assert "gone" in line and "ask again" in line


def test_an_agent_that_waits_for_its_answer_is_not_gone(repo):
    """A lane that gave its lease back and waits with `ddflow wait --approval`."""
    asked = _ask(repo, "paused", "p", age=7 * HOUR)
    now = time.time()
    WT.register(repo, WT.Waiter("paused", since=now, until=now + HOUR, pid=current_pid()))
    assert asked in _shown(_relay(repo)) and _state(repo, asked) == "pending"


@pytest.mark.parametrize("given", [("--approval", "Qp"), ("--approval=Qp",)])
@pytest.mark.parametrize(
    "program",
    [
        ("/x/ddflow",),
        ("/x/python3", "/x/ddflow"),
        ("python", "-m", "ddflow"),
        ("python3.13", "-P", "-W", "ignore", "-Xdev", "/x/ddflow"),
    ],
)
def test_a_request_that_a_process_waits_for_is_not_closed(repo, monkeypatch, given, program):
    """`ddflow wait --approval ID` is in no register."""
    asked, left = (_ask(repo, "paused", n, age=7 * HOUR) for n in ("p", "left"))
    lines = [
        (*program, "--agent", "paused", "wait", *given),
        ("python", "other.py", "wait", "--approval", left),
        ("python", "other.py", "ddflow", "wait", "--approval", left),
        ("python", "-c", "ddflow", "wait", "--approval", left),
        ("python", "-P"),
        ("grep", "wait", left),
        ("sh",),
    ]
    monkeypatch.setattr(
        AR.procscan, "snapshot", lambda: [SimpleNamespace(argv=line) for line in lines]
    )
    assert _shown(_relay(repo)) == [asked]
    assert (_state(repo, asked), _state(repo, left)) == ("pending", "expired")


def test_nothing_is_closed_by_age_when_nobody_can_say_which_lanes_live(repo, monkeypatch):
    left = _ask(repo, "gone", "left", age=7 * HOUR)
    monkeypatch.setattr(AR.REG, "entries_checked", lambda _repo: ([], False))
    data = _relay(repo)
    assert _state(repo, left) == "pending" and left in _shown(data)
    assert "cannot tell" in data["text"]


@pytest.mark.parametrize("twin", [False, True], ids=["old", "old and filed twice"])
def test_a_request_whose_answer_was_refused_now_stays_open(repo, monkeypatch, twin):
    asked = _ask(repo, "gone", "ours", age=8 * HOUR)
    if twin:
        row = next(e for e in EventLog(repo, "x").read_all() if e.subject == asked)
        _write(repo, "gone", "Qtwin", row.data, 7 * HOUR)
    got = outcome.refused("approvals.attest", "x", id=[], refused=[{"id": asked, "reason": "no"}])
    monkeypatch.setattr(AR.AH, "approvals_attest_all", lambda *_a, **_k: got)
    out = AR.approvals_relay(repo, attest=True, agent="control")
    assert out.exit == outcome.REFUSED and _state(repo, asked) == "pending"
    assert asked in _shown(out.data)


def test_a_question_that_ended_unanswered_is_named(repo):
    lost = _ask(repo, "w", "lost", age=30 * HOUR, kind="question")
    old = _ask(repo, "w", "ancient", age=10 * 24 * HOUR, kind="question")
    again = _ask(repo, "w", "again", age=30 * HOUR, kind="question")
    row = next(e for e in EventLog(repo, "w").read_all() if e.subject == again)
    _write(repo, "w", "Qnew", {**row.data, "expires_at": _ago(-HOUR)})
    approval = _ask(repo, "w", "appr", age=30 * HOUR)
    data = _relay(repo)
    assert [u["id"] for u in data["unanswered"]] == [lost]
    assert lost in data["text"] and "ended unanswered" in data["text"]
    assert not any(i in data["text"] for i in (old, again + " ", approval))


def test_a_question_that_ended_unanswered_is_told_when_nothing_else_waits(repo):
    lost = _ask(repo, "w", "lost", age=30 * HOUR, kind="question")
    out = AR.approvals_relay(repo, agent="control")
    assert out.exit == outcome.OK and lost in out.data["text"]


def test_a_held_approval_is_told_with_its_reason_and_stays_open(repo):
    held = _ask(repo, "gone", "held", age=7 * HOUR)
    other = _ask(repo, "w", "other")
    data = _relay(repo, hold=[f"{held}=its turn in the merge order = later"])
    assert _state(repo, held) == "pending" and _shown(data) == [other]
    assert f"{held}: held back: its turn in the merge order = later" in data["text"]
    before = len(EventLog(repo, "x").read_all())
    _relay(repo, hold=[f"{held}=x"])
    assert len(EventLog(repo, "x").read_all()) == before, "it writes no event"


@pytest.mark.parametrize("hold", ["Qx", "Qx=", "=why", "Qq=a question is never held"])
def test_a_hold_that_cannot_be_told_to_the_person_is_refused(repo, hold, monkeypatch):
    _ask(repo, "w", "q", kind="question")
    monkeypatch.setattr(AR, "_attest_step", lambda *_a: pytest.fail("refused before anything"))
    out = AR.approvals_relay(repo, hold=[hold], attest=True, agent="control")
    assert out.exit == outcome.REFUSED and "--hold" in out.reason


def test_a_hold_of_what_waits_no_longer_is_said(repo):
    _ask(repo, "w", "other")
    assert "Qgone: nothing to hold back" in _relay(repo, hold=["Qgone=why"])["text"]


def test_a_live_lane_comes_before_an_older_request_of_the_control_session(repo, lane):
    control = _ask(repo, "control", "c", age=HOUR)
    later, sooner = _ask(repo, lane, "l2", age=10), _ask(repo, lane, "l1", age=20)
    assert _shown(_relay(repo)) == [sooner, later, control]


def test_the_text_says_how_the_dialogs_follow_each_other(repo):
    for i in range(5):
        _ask(repo, "w", f"n{i}")
    text = _relay(repo)["text"]
    steps = ("'ask me'", "one after the other", "dismiss", "background", "already shown")
    begin = text.index(steps[0])
    at = [text.index(s, begin) for s in steps]
    assert at == sorted(at) and "Q51b2c9bce6" in text and "Qcd6bd52d32" in text
    assert "dialog 1 of 2" in text and "dialog 2 of 2" in text


def test_the_command_line_holds_and_answers_nothing(repo):
    installed_project(repo)
    held, other = _ask(repo, "w", "held"), _ask(repo, "w", "other")
    code, out, err = run_cli(
        repo, "approvals", "relay", "--hold", f"{held}=later", "--hold", "Qz=no", agent="control"
    )
    assert code == 0, out + err
    assert "held back: later" in out and "Qz: nothing to hold back" in out and other in out
    kinds = {e.kind for e in EventLog(repo, "x").read_all() if e.kind.startswith("ask.")}
    assert kinds == {"ask.requested"}
