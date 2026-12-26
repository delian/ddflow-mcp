"""AA-wait-lane-attention: `ddflow spawn wait` with no lane waits on ALL the caller's lanes.

One bounded blocking call that returns as soon as one lane ends (with its end class), ends
unfinished, fails, stalls, or raises a question or approval request, naming the lane, the reason
and the next call. A cursor keeps nothing reported twice or missed between calls; a timeout says
what still runs and the call that waits again. Fake lanes only: registry entries and events.
"""

from __future__ import annotations

import os
import time

from conftest import run_cli

from ddflow.infra.log import EventLog
from ddflow.services import jobs as J
from ddflow.services.lanes import registry as REG
from ddflow.services.spawn import attention as AT

# --- the pure scan ---------------------------------------------------------------------------


def _lane(name="a", state="ended", klass="ok", **over):
    base = {
        "lane": name, "item": f"I-{name}", "state": state, "class": klass,
        "holder": f"h-{name}", "ended_at": 100.0,
    }  # fmt: skip
    base.update(over)
    return base


def test_reasons_follow_the_end_class():
    rows = [
        _lane("ok", klass="ok"),
        _lane("un", klass="unfinished"),
        _lane("cr", state="failed", klass="crash"),
        _lane("st", klass="permission_stall"),
        _lane("go", state="gone", klass=None),
    ]
    got = AT.scan(rows, [], set(), cap=10)
    why = {e["lane"]: e["reason"] for e in got.events}
    assert why == {
        "ok": "ended", "un": "unfinished", "cr": "failed", "st": "stalled", "go": "stalled",
    }  # fmt: skip
    nxt = {e["lane"]: e["next"] for e in got.events}
    assert nxt["ok"] == "ddflow spawn status ok --result"
    assert nxt["go"] == "ddflow spawn stop go"


def test_a_gone_supervisor_with_a_live_agent_is_reported_again_once_it_can_be_settled():
    busy = _lane("g", state="gone", klass=None, supervisor_pid=7, agent_alive=True)
    first = AT.scan([busy], [], set(), cap=5)
    assert first.events[0]["next"] == "ddflow spawn status g"
    same = AT.scan([busy], [], AT.parse_cursor(first.cursor), cap=5)
    assert same.events == []  # unchanged state: not repeated
    dead = dict(busy, agent_alive=False)
    later = AT.scan([dead], [], AT.parse_cursor(first.cursor), cap=5)
    assert [e["next"] for e in later.events] == ["ddflow spawn stop g"]


def test_an_unreadable_end_is_unchecked_not_failed():
    got = AT.scan([_lane("u", klass="unchecked")], [], set(), cap=5)
    assert got.events[0]["reason"] == "unchecked"


def test_a_corrected_end_class_is_reported_again():
    first = AT.scan([_lane("c", klass="ok")], [], set(), cap=5)
    fixed = AT.scan(
        [_lane("c", state="failed", klass="crash")], [], AT.parse_cursor(first.cursor), cap=5
    )
    assert [e["reason"] for e in fixed.events] == ["failed"]


def test_an_end_without_a_record_is_not_called_a_success():
    got = AT.scan([_lane("n", klass=None)], [], set(), cap=5)
    assert got.events[0]["reason"] == "unchecked"


def test_two_failed_runs_of_one_lane_with_no_end_time_are_two_events():
    one = _lane("r", state="failed", klass=None, ended_at=0, started_at=10.0)
    first = AT.scan([one], [], set(), cap=5)
    two = dict(one, started_at=20.0)
    assert len(AT.scan([two], [], AT.parse_cursor(first.cursor), cap=5).events) == 1


def test_a_question_or_approval_of_a_lane_is_attention_for_it():
    asks = [
        {"id": "Q1", "requested_by": "h-a", "type": "question", "verb": ""},
        {
            "id": "Q2",
            "requested_by": "h-a",
            "type": "approval",
            "verb": "review.force",
            "min_level": 1,
        },
        {"id": "Q3", "requested_by": "someone-else", "type": "question", "verb": ""},
    ]
    got = AT.scan([_lane("a", state="running", klass=None)], asks, set(), cap=10)
    assert [(e["lane"], e["reason"], e["ask"]) for e in got.events] == [
        ("a", "question", "Q1"),
        ("a", "approval", "Q2"),
    ]
    assert "Q1" in got.events[0]["next"]
    assert got.running == ["a"]  # it still runs: a later timed-out call still names it


def test_a_running_lane_is_not_attention_and_is_listed_as_running():
    got = AT.scan([_lane("r", state="running", klass=None)], [], set(), cap=10)
    assert got.events == [] and got.running == ["r"]


def test_the_cursor_reports_each_thing_once_and_loses_none():
    rows = [_lane("a"), _lane("b")]
    first = AT.scan(rows, [], set(), cap=1)  # bounded: only one reported, the other stays unseen
    assert len(first.events) == 1 and first.more == 1
    second = AT.scan(rows, [], AT.parse_cursor(first.cursor), cap=1)
    assert len(second.events) == 1 and second.events[0]["lane"] != first.events[0]["lane"]
    third = AT.scan(rows, [], AT.parse_cursor(second.cursor), cap=1)
    assert third.events == [] and third.more == 0


def test_a_resumed_lane_that_ends_again_is_a_new_event():
    first = AT.scan([_lane("a", ended_at=100.0)], [], set(), cap=5)
    again = AT.scan([_lane("a", ended_at=200.0)], [], AT.parse_cursor(first.cursor), cap=5)
    assert len(again.events) == 1


def test_the_cursor_drops_keys_that_can_no_longer_appear():
    first = AT.scan([_lane("a"), _lane("b")], [], set(), cap=5)
    later = AT.scan([_lane("b")], [], AT.parse_cursor(first.cursor), cap=5)
    assert "a" not in later.cursor and "b" in later.cursor


def test_a_cursor_scan_emits_is_always_read_back_whole():
    rows = [_lane(f"lane-{i:04d}-" + "x" * 30) for i in range(500)]
    first = AT.scan(rows, [], set(), cap=500)
    again = AT.scan(rows, [], AT.parse_cursor(first.cursor), cap=500)
    assert len(first.events) == 500 and again.events == []


def test_a_garbled_cursor_is_read_as_empty_not_as_a_crash():
    assert AT.parse_cursor(",,") == set()
    assert isinstance(AT.parse_cursor(None), set)


# --- the api, over real registry files --------------------------------------------------------


def _register(repo, name, *, state="running", master="boss", holder=None, alive=True, klass=None):
    pid = os.getpid() if alive else 0
    REG.write(
        REG.Entry(
            lane=name, repo=str(repo.resolve()), item=f"I-{name}", template="kl",
            master=master, holder=holder or f"h-{name}", worktree=str(repo / "wt"),
            state=state, supervisor_pid=pid,
            supervisor_start=J.proc_start(pid) if pid else "",
            started_at=time.time(), ended_at=time.time() if state != "running" else 0.0,
        )
    )  # fmt: skip
    if klass:
        EventLog(repo, name).append(
            "lane.ended", f"I-{name}",
            {"lane": name, "item": f"I-{name}", "class": klass, "exit_code": 0,
             "exit_meaning": "x", "tokens": None, "cost_usd": None, "detail": ""},
        )  # fmt: skip


def _wait(repo, **kw):
    from ddflow.api import spawn as api

    kw.setdefault("timeout_s", 0)
    kw.setdefault("agent", "boss")
    return api.spawn(repo, verb="wait", **kw)


def test_wait_with_no_lane_returns_the_lane_that_ended(repo):
    run_cli(repo, "init")
    _register(repo, "run1")
    _register(repo, "done1", state="ended", alive=False, klass="ok")
    out = _wait(repo)
    assert out.exit == 0, out.reason
    ev = out.data["lane"]["attention"]
    assert [(e["lane"], e["reason"]) for e in ev] == [("done1", "ended")]
    assert out.data["lane"]["running"] == ["run1"]
    assert out.data["lane"]["seen"] and "--seen" in out.data["lane"]["poll"]
    assert "done1" in out.data["text"] and "ddflow spawn status done1 --result" in out.data["text"]


def test_a_second_call_with_the_cursor_reports_nothing_again(repo):
    run_cli(repo, "init")
    _register(repo, "run1")
    _register(repo, "done1", state="ended", alive=False, klass="ok")
    first = _wait(repo)
    again = _wait(repo, cursor=first.data["lane"]["seen"])
    assert again.exit == 2  # nothing needs attention: bounded timeout, not an error
    lane = again.data["lane"]
    assert lane["timed_out"] is True and lane["running"] == ["run1"]
    assert "ddflow spawn wait" in lane["poll"] and lane["seen"]


def test_only_lanes_this_caller_is_master_of_count(repo):
    run_cli(repo, "init")
    _register(repo, "theirs", state="ended", alive=False, master="other", klass="ok")
    out = _wait(repo)
    assert out.exit == 2 and out.data["lane"]["attention"] == []


def test_a_lane_question_wakes_the_wait(repo):
    run_cli(repo, "init")
    _register(repo, "run1")
    rc, _o, _e = run_cli(repo, "approvals", "question", "which db?", agent="h-run1")
    assert rc == 0, _e
    out = _wait(repo)
    assert out.exit == 0, out.reason
    ev = out.data["lane"]["attention"][0]
    assert (ev["lane"], ev["reason"]) == ("run1", "question") and ev["ask"] in ev["next"]
    assert "digest" in ev and "expires_at" in ev


def test_no_lanes_at_all_says_so_with_the_call_that_starts_one(repo):
    run_cli(repo, "init")
    out = _wait(repo)
    assert out.exit == 2 and "no lanes" in out.data["text"]
    assert out.data["lane"]["timed_out"] is False  # nothing to wait for is not a timeout


def test_a_non_finite_timeout_is_refused(repo):
    run_cli(repo, "init")
    out = _wait(repo, timeout_s=float("nan"))
    assert out.exit == 3


def test_the_cli_reaches_it(repo):
    run_cli(repo, "init")
    _register(repo, "done1", state="ended", alive=False, klass="ok")
    rc, out, _e = run_cli(repo, "spawn", "wait", "--timeout", "0", agent="boss")
    assert rc == 0 and "done1" in out


def test_the_caller_is_the_resolved_identity_not_the_raw_argument(repo, monkeypatch):
    run_cli(repo, "init")
    _register(repo, "mine", state="ended", alive=False, master="boss", klass="ok")
    _register(repo, "theirs", state="ended", alive=False, master="other", klass="ok")
    monkeypatch.setenv("DDFLOW_AGENT", "boss")
    out = _wait(repo, agent="")
    assert [e["lane"] for e in out.data["lane"]["attention"]] == ["mine"]


def test_an_unreadable_entry_is_never_read_as_no_lanes(repo):
    run_cli(repo, "init")
    REG.directory(repo).mkdir(parents=True, exist_ok=True)
    (REG.directory(repo) / "broken.json").write_text("{not json")
    out = _wait(repo)
    assert out.exit == 1 and "broken" in out.reason
    _register(repo, "done1", state="ended", alive=False, klass="ok")
    out = _wait(repo)
    assert out.exit == 0 and out.data["lane"]["unreadable"] == ["broken"]
    assert "broken" in out.data["text"]


def test_an_unreadable_entry_is_named_beside_a_readable_running_lane_on_timeout(repo):
    run_cli(repo, "init")
    REG.directory(repo).mkdir(parents=True, exist_ok=True)
    (REG.directory(repo) / "broken.json").write_text("{not json")
    _register(repo, "run1")
    out = _wait(repo)
    assert out.exit == 2 and out.data["lane"]["unreadable"] == ["broken"]
    assert "broken" in out.data["text"] and out.data["lane"]["running"] == ["run1"]


def test_an_ask_event_keeps_the_digest_and_expiry():
    ask = {"id": "A", "requested_by": "h-a", "type": "approval", "verb": "v",
           "digest": "d123", "expires_at": "2026-12-20T00:00:00Z", "min_level": 1}  # fmt: skip
    got = AT.scan([_lane("a", state="running", klass=None)], [ask], set(), cap=5)
    assert got.events[0]["digest"] == "d123" and got.events[0]["expires_at"].startswith("2026")


def test_a_harness_master_argument_does_not_hide_the_callers_lanes(repo):
    run_cli(repo, "init")
    _register(repo, "mine", state="ended", alive=False, master="boss", klass="ok")
    out = _wait(repo, master="person")
    assert [e["lane"] for e in out.data["lane"]["attention"]] == ["mine"]


def test_an_older_runs_end_record_does_not_classify_a_resumed_run(repo):
    run_cli(repo, "init")
    _register(repo, "r1", state="ended", alive=False, klass="ok")  # record written now
    entry = REG.read(repo, "r1")
    REG.write(REG.Entry(**{**entry.to_dict(), "started_at": time.time() + 3600}))  # resumed later
    out = _wait(repo)
    assert [(e["lane"], e["reason"]) for e in out.data["lane"]["attention"]] == [
        ("r1", "unchecked")
    ]
