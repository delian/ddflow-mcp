"""The periodic status report (AE-status-report-job, D-periodic-status-report).

Every repository here is a temporary one: nothing installs a timer, and nothing touches the
checkout under test.
"""

from __future__ import annotations

import contextlib
import importlib

import pytest
from conftest import run_cli
from helpers import tool_json

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.config import Config
from ddflow.core import clock
from ddflow.core import outcome as O
from ddflow.infra.log import EventLog
from ddflow.services import status_report as SS
from ddflow.surfaces.mcp import Server

SR = importlib.import_module("ddflow.api.reporting.status_report")
ST = importlib.import_module("ddflow.api.schedule_tick")
RTR = importlib.import_module("ddflow.services.recovery_trigger")

HOUR = 3600.0
ORDER = [
    "approvals",
    "digest",
    "main",
    "lanes",
    "recovery",
    "jobs",
    "progress",
    "bugs",
    "changes",
    "cost",
]


def _seed(repo, *, claim=True):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "X", "--title", "X fixture", "--globs", "f.py")
    if claim:
        assert run_cli(repo, "claim", "X", "--no-worktree", agent="holder")[0] == 0


def _set(repo, key, value):
    code, out, err = run_cli(repo, "config", "--set", key, value)
    assert code == 0, (out, err)


def _ask(repo, text="which colour?"):
    code, out, err = run_cli(repo, "approvals", "question", text, agent="holder")
    assert code == 0, (out, err)


def _ids(out):
    return [s["id"] for s in out.data["sections"]]


def _backdate(repo, seconds):
    """Put the report's clock ``seconds`` into the past, as if it last spoke then."""
    state = SS.load(repo)
    state["last_at"] = CLOCK.wall() - seconds
    state.pop("looked_at", None)  # as long ago as the report itself
    SS.save(repo, state)


# -- when -----------------------------------------------------------------------------------------


def _due(cfg, state, now, *, working=True, waiting=()):
    return SS.decide(cfg, state, now, working=working, waiting=list(waiting))


def test_the_first_look_starts_the_hour_and_sends_nothing(repo):
    cfg = Config()
    assert cfg.status_report.enabled and cfg.status_report.interval_s == 3600
    d = _due(cfg, {}, 1000.0)
    assert (d.due, d.arm) == ("", True)
    armed = {"armed_at": 1000.0}
    assert _due(cfg, armed, 1000.0 + HOUR - 1).due == ""
    assert _due(cfg, armed, 1000.0 + HOUR).due == "interval"


def test_an_idle_project_is_quiet_unless_configured_otherwise(repo):
    cfg = Config()
    old = {"last_at": 0.0}
    assert _due(cfg, old, 10 * HOUR, working=False).due == ""
    cfg.status_report.while_idle = True
    assert _due(cfg, old, 10 * HOUR, working=False).due == "interval"


def test_a_new_wait_for_a_person_is_sent_at_once_and_only_once(repo):
    cfg = Config()
    state = {"last_at": 1000.0, "waiting": ["Q1"]}
    assert _due(cfg, state, 1001.0, waiting=["Q1"]).due == ""
    assert _due(cfg, state, 1001.0, waiting=["Q1", "Q2"]).due == "waiting"
    assert _due(cfg, state, 1001.0, working=False, waiting=["Q2"]).due == "waiting"
    cfg.status_report.urgent = False
    assert _due(cfg, state, 1001.0, waiting=["Q2"]).due == ""


def test_disabled_is_never_due(repo):
    cfg = Config()
    cfg.status_report.enabled = False
    assert _due(cfg, {"last_at": 0.0}, 10 * HOUR, waiting=["Q9"]).due == ""


def test_a_lease_counts_as_work_and_an_empty_queue_does_not(repo):
    _seed(repo, claim=False)
    assert run_cli(repo, "status-report", "--if-due")[0] == 2
    assert SR.snapshot(repo).working is False
    assert run_cli(repo, "claim", "X", "--no-worktree", agent="holder")[0] == 0
    assert SR.snapshot(repo).working is True


# -- what -----------------------------------------------------------------------------------------


def test_the_report_has_every_section_and_progress_without_a_change(repo):
    _seed(repo)
    first = SR.periodic_report(repo)
    assert first.exit == 0, first.reason
    assert sorted(_ids(first)) == sorted(ORDER)
    again = SR.periodic_report(repo)
    assert "Progress:" in again.data["text"]
    by = {s["id"]: s for s in again.data["sections"]}
    assert by["progress"]["status"] == "ok"
    assert by["cost"]["status"] == "unavailable"  # nothing measured: never zero
    assert "Cost: unavailable" in again.data["text"]


def test_missed_reports_merge_into_one_since_the_last(repo):
    _seed(repo)
    _backdate(repo, 5 * HOUR)
    last = SS.load(repo)["last_at"]
    out = SR.periodic_report(repo, if_due=True)
    assert out.exit == 0, out.reason
    assert out.data["since"] == clock.iso_at(last, timespec="seconds")
    assert run_cli(repo, "status-report", "--if-due")[0] == 2


def test_what_waits_for_a_person_goes_first(repo):
    _seed(repo)
    _set(repo, "status_report.sections", '["progress", "lanes", "approvals"]')
    _ask(repo)
    out = SR.periodic_report(repo)
    assert _ids(out) == ["approvals", "progress", "lanes"]
    text = out.data["text"]
    assert text.index("Approvals and questions:") < text.index("Progress:")


def test_a_user_reorders_removes_and_adds_their_own_checklist(repo):
    _seed(repo)
    _set(repo, "status_report.sections", '["lanes", "checklist", "progress"]')
    _set(repo, "status_report.checklist", '["is the GPU free?", "a", "b", "c", "d", "e", "f"]')
    out = SR.periodic_report(repo)
    assert _ids(out) == ["lanes", "checklist", "progress"]
    text = out.data["text"]
    assert "[ ] is the GPU free?" in text and "[ ] f" in text  # the user's own list is not cut
    _set(repo, "status_report.sections", "[]")
    assert _ids(SR.periodic_report(repo))[-1] == "checklist"  # appended when not placed
    _set(repo, "status_report.sections", '["nope"]')
    _set(repo, "status_report.checklist", "[]")
    assert SR.periodic_report(repo).data["sections"][0]["status"] == "unavailable"


def test_a_report_with_no_readable_section_is_not_a_success_and_moves_nothing(repo, monkeypatch):
    _seed(repo)
    SR.periodic_report(repo, deliver=True)  # an unread report waits
    _set(repo, "status_report.sections", '["nope"]')
    _backdate(repo, 2 * HOUR)
    before = SS.load(repo)
    started = []
    monkeypatch.setattr(SR.RTR, "start", lambda *a, **k: started.append(1) or True)
    assert SR.periodic_report(repo).exit == O.NOTHING
    out = SR.periodic_report(repo, if_due=True, deliver=True)
    assert out.exit == O.NOTHING and "unavailable" in out.reason
    assert out.data["sections"][0]["status"] == "unavailable"
    assert SS.load(repo) == before  # the clock and the unread report stay
    assert started  # a typo in the template does not stop the recovery pass


# -- delivery -------------------------------------------------------------------------------------


def test_an_explicit_tick_keeps_the_due_report_for_the_next_brief(repo):
    _seed(repo)
    _backdate(repo, 2 * HOUR)
    code, out, err = run_cli(repo, "schedule", "tick")
    assert code == 0, (out, err)
    assert "status_report" in out
    first = run_cli(repo, "brief", agent="lead")[1]
    assert "# status report" in first
    assert "# status report" not in run_cli(repo, "brief", agent="lead")[1]  # once per agent
    assert "# status report" in run_cli(repo, "brief", agent="other")[1]


def test_brief_delivery_can_be_turned_off(repo):
    _seed(repo)
    _set(repo, "status_report.in_brief", "false")
    _backdate(repo, 2 * HOUR)
    run_cli(repo, "schedule", "tick")
    assert "# status report" not in run_cli(repo, "brief", agent="lead")[1]


def test_a_configured_wake_sink_delivers_it(repo, tmp_path):
    _seed(repo)
    steer = tmp_path / "steer.txt"
    _set(repo, "wake.sink", "steer")
    _set(repo, "wake.steer", str(steer))
    _backdate(repo, 2 * HOUR)
    run_cli(repo, "schedule", "tick")
    assert "# status report" in steer.read_text()
    assert not SS.load(repo).get("unread")


@pytest.mark.parametrize("sink", ["watch", "monitor"])
def test_a_detached_pass_keeps_the_report_when_the_sink_is_only_its_own_stdout(repo, sink, capsys):
    _seed(repo)
    _set(repo, "wake.sink", sink)
    _backdate(repo, 2 * HOUR)
    assert SR.main([str(repo), "lead"]) == 0  # its stdout is a log nobody watches
    assert "# status report" not in capsys.readouterr().out
    assert "# status report" in SS.brief_block(repo, Config.load(repo), "lead")
    _backdate(repo, 2 * HOUR)
    code, out, err = run_cli(repo, "schedule", "tick")  # here the caller reads stdout
    assert code == 0 and "# status report" in out, (out, err)
    assert "unread" not in SS.load(repo)


def test_a_due_report_from_a_lazy_call_runs_detached(repo, monkeypatch):
    _seed(repo)
    started = []
    monkeypatch.setattr(SR, "spawn", lambda repo, agent: started.append(agent) or True)
    ST.lazy(repo, via="brief", agent="lead")
    assert started == []  # first look only starts the hour
    _backdate(repo, 2 * HOUR)
    ST.lazy(repo, via="brief", agent="lead", dry_run=True)
    assert started == []
    ST.lazy(repo, via="brief", agent="lead")
    ST.lazy(repo, via="brief", agent="lead")
    assert len(started) == 1  # not again while the first attempt is fresh
    _set(repo, "scheduler.tick", "off")
    _backdate(repo, 2 * HOUR)
    state = SS.load(repo)
    state.pop("tried_at", None)
    SS.save(repo, state)
    ST.lazy(repo, via="brief", agent="lead")
    assert len(started) == 1


def test_the_detached_pass_sends_the_report(repo):
    _seed(repo)
    _backdate(repo, 2 * HOUR)
    assert SR.main([str(repo), "lead"]) == 0
    assert "# status report" in SS.load(repo)["unread"]["text"]


def test_crashed_work_triggers_the_recovery_pass_unless_off(repo, monkeypatch):
    _seed(repo)
    calls = []
    monkeypatch.setattr(RTR, "start", lambda repo, **kw: calls.append(kw["agent"]) or True)
    _backdate(repo, 2 * HOUR)
    out = SR.periodic_report(repo, if_due=True)
    assert calls and out.data["recovery_started"] is True
    _set(repo, "status_report.recover", "false")
    calls.clear()
    _backdate(repo, 2 * HOUR)
    assert SR.periodic_report(repo, if_due=True).data["recovery_started"] is False
    assert calls == []


def test_mcp_has_the_same_report(repo):
    _seed(repo)
    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_job", "arguments": {"action": "status_report"}},
        }
    )
    body = tool_json(reply["result"])
    assert body["text"].startswith("# status report")


def test_reading_the_report_writes_no_event(repo):
    _seed(repo)
    before = len(EventLog(repo, "holder").read_all())
    SR.periodic_report(repo)
    assert len(EventLog(repo, "holder").read_all()) == before


def test_a_waiting_item_at_the_first_look_still_starts_the_hour(repo, monkeypatch):
    _seed(repo)
    _ask(repo)
    monkeypatch.setattr(SR, "spawn", lambda repo, agent: True)
    ST.lazy(repo, via="brief", agent="lead")
    assert SS.load(repo).get("armed_at")


def test_reading_on_demand_leaves_the_periodic_clock_and_the_unread_report(repo):
    _seed(repo)
    _backdate(repo, 2 * HOUR)
    run_cli(repo, "schedule", "tick")
    before = SS.load(repo)
    assert run_cli(repo, "status-report", agent="sub")[0] == 0
    assert SS.load(repo) == before


def test_the_spawned_process_really_runs_this_code(repo):
    _seed(repo)
    _backdate(repo, 2 * HOUR)
    assert SR.spawn(repo, "lead")
    deadline = CLOCK.monotonic() + 90
    while not SS.load(repo).get("unread") and CLOCK.monotonic() < deadline:
        CLOCK.sleep(0.5)
    log = repo / ".ddflow" / "local" / "status-report.log"
    assert SS.load(repo).get("unread"), log.read_text() if log.exists() else "no log"


def test_the_report_in_a_brief_is_cut_to_its_room(repo):
    _seed(repo)
    _set(repo, "status_report.brief_chars", "200")
    _backdate(repo, 2 * HOUR)
    run_cli(repo, "schedule", "tick")
    block = SS.brief_block(repo, Config.load(repo), "lead")
    assert block.startswith("# status report") and len(block) < 260
    assert "(cut; changes: ddflow delta --since " in block


def test_a_failed_detached_pass_exits_with_its_failure(repo, monkeypatch):
    _seed(repo)
    _backdate(repo, 2 * HOUR)
    monkeypatch.setattr(SR, "_build", lambda *a: O.failed("delta", "boom"))
    assert SR.main([str(repo), "lead"]) == O.FAIL


def test_a_wait_without_a_sink_is_built_at_once_for_the_brief(repo, monkeypatch):
    _seed(repo)
    SR.periodic_report(repo, deliver=True)  # the clock runs, nothing waits yet
    _ask(repo)
    started = []
    monkeypatch.setattr(SR, "spawn", lambda repo, agent: started.append(agent) or True)
    ST.lazy(repo, via="brief", agent="lead")
    assert len(started) == 1


def test_an_unreadable_detached_pass_does_not_exit_zero(repo):
    _seed(repo)
    _set(repo, "status_report.sections", '["nope"]')
    _backdate(repo, 2 * HOUR)
    assert SR.main([str(repo), "lead"]) == O.NOTHING
    _set(repo, "status_report.sections", "[]")
    assert SR.main([str(repo), "lead"]) == 0
    assert SR.main([str(repo), "lead"]) == 0  # not due now: an ordinary quiet pass


def test_an_idle_project_does_not_start_the_hour_by_being_called(repo, monkeypatch):
    _seed(repo, claim=False)
    started = []
    monkeypatch.setattr(SR, "spawn", lambda repo, agent: started.append(agent) or True)
    ST.lazy(repo, via="brief", agent="lead")
    assert "armed_at" not in SS.load(repo)
    start = CLOCK.wall()

    class Later:
        def wall(self):
            return start + 2 * HOUR

    monkeypatch.setattr(SR, "CLOCK", Later())
    monkeypatch.setattr(SS, "working", lambda *a: True)  # work starts two hours later
    ST.lazy(repo, via="brief", agent="lead")
    assert started == [] and SS.load(repo)["armed_at"] == start + 2 * HOUR


def test_the_cut_names_the_commands_that_show_what_was_cut(repo):
    _seed(repo)
    _set(repo, "status_report.brief_chars", "300")
    _set(repo, "status_report.sections", '["progress", "checklist", "lanes"]')
    _set(repo, "status_report.checklist", '["is the GPU free?"]')
    _backdate(repo, 2 * HOUR)
    run_cli(repo, "schedule", "tick")
    since = clock.iso_at(SS.load(repo)["unread"]["since"], timespec="seconds")
    block = SS.brief_block(repo, Config.load(repo), "lead")
    assert len(block) <= 300
    hint = block.strip().splitlines()[-1].removeprefix("(cut; ").removesuffix(")")
    changes, checklist = (part.split(": ", 1)[1] for part in hint.split("; "))
    assert changes == f"ddflow delta --since {since} --sections progress,lanes"
    code, out, err = run_cli(repo, *changes.split()[1:])
    assert code == 0 and since in out and out.index("Progress:") < out.index("Lanes"), (out, err)
    code, out, err = run_cli(repo, *checklist.split()[1:])
    assert code == 0 and "is the GPU free?" in out, (out, err)


def test_an_explicit_tick_says_why_an_unreadable_report_was_not_sent(repo):
    _seed(repo)
    _backdate(repo, 2 * HOUR)
    assert "status report:" not in run_cli(repo, "schedule", "tick", "--dry-run")[1]
    _set(repo, "status_report.sections", '["nope"]')
    _code, out, err = run_cli(repo, "schedule", "tick")
    assert "status report: every requested section is unavailable" in out, (out, err)
    assert "sent (" not in out
    _set(repo, "status_report.enabled", "false")
    assert "status report:" not in run_cli(repo, "schedule", "tick")[1]


def test_a_wait_that_arrives_while_the_report_is_built_is_not_sent_twice(repo, monkeypatch):
    _seed(repo)
    _backdate(repo, 2 * HOUR)
    real = SR.delta_report

    def asked_meanwhile(*args, **kwargs):
        _ask(repo)
        monkeypatch.setattr(SR, "delta_report", real)
        return real(*args, **kwargs)

    monkeypatch.setattr(SR, "delta_report", asked_meanwhile)
    first = SR.periodic_report(repo, if_due=True, deliver=True)
    assert "approvals" in first.data["needs_person"]
    assert SR.periodic_report(repo, if_due=True, deliver=True).exit == O.NOTHING


def test_a_sent_report_does_not_hold_back_the_next_urgent_one(repo):
    _seed(repo)
    state = {"tried_at": CLOCK.wall()}
    assert "tried_at" not in SS.sent(state, CLOCK.wall(), ["Q1"])


def test_many_waits_are_never_news_twice(repo):
    many = [f"w{n}" for n in range(SS.REMEMBERED + 1)]
    state = SS.sent({}, 1000.0, many)
    assert _due(Config(), state, 1001.0, waiting=many).due == ""
    gone = SS.sent(state, 1002.0, ["new"])
    assert len(gone["waiting"]) <= SS.REMEMBERED + 1


@pytest.mark.parametrize("limit", [1, 10, 200])
def test_the_cut_never_exceeds_its_room(repo, limit):
    _seed(repo)
    SS.save(repo, {"unread": {"text": "# status report\n" + "x\n" * 500, "seen": []}})
    assert len(SS.brief_block(repo, Config.load(repo), "lead", room=limit)) <= limit


def test_an_unread_report_is_merged_into_the_next(repo):
    _seed(repo)
    _backdate(repo, 3 * HOUR)
    first = SR.periodic_report(repo, deliver=True)
    state = SS.load(repo)
    state["last_at"] -= 2 * HOUR  # the next one is due, the first one still unread
    SS.save(repo, state)
    second = SR.periodic_report(repo, if_due=True, deliver=True)
    assert second.data["since"] == first.data["since"]
    assert "# status report" in SS.take_unread(repo, "lead")["text"]
    state = SS.load(repo)
    state["last_at"] -= 2 * HOUR
    SS.save(repo, state)
    third = SR.periodic_report(repo, if_due=True, deliver=True)
    assert third.data["since"] != first.data["since"]  # somebody read it


def test_automatic_calls_look_for_new_waits_at_most_once_per_tick_interval(repo, monkeypatch):
    _seed(repo)
    SR.periodic_report(repo, deliver=True)
    looked = []
    real = SS.waiting_ids
    monkeypatch.setattr(SS, "waiting_ids", lambda *a: looked.append(1) or real(*a))
    monkeypatch.setattr(SR, "spawn", lambda repo, agent: True)
    for _ in range(3):
        ST.lazy(repo, via="brief", agent="lead")
    assert len(looked) == 1


def test_a_look_another_caller_just_took_is_seen_under_the_lock(repo, monkeypatch):
    _seed(repo)
    SR.periodic_report(repo, deliver=True)
    looked = []
    monkeypatch.setattr(SS, "waiting_ids", lambda *a: looked.append(1) or [])
    real = SS.locked

    @contextlib.contextmanager
    def after_another(path):
        SS.save(path, {**SS.load(path), "looked_at": CLOCK.wall()})  # it got in first
        with real(path) as held:
            yield held

    monkeypatch.setattr(SS, "locked", after_another)
    ST.lazy(repo, via="brief", agent="lead")
    assert looked == []


def test_an_idle_project_past_its_interval_is_not_looked_at_on_every_call(repo, monkeypatch):
    _seed(repo, claim=False)
    SR.periodic_report(repo, deliver=True)
    _backdate(repo, 2 * HOUR)
    looked = []
    monkeypatch.setattr(SS, "waiting_ids", lambda *a: looked.append(1) or [])
    for _ in range(3):
        ST.lazy(repo, via="brief", agent="lead")
    assert len(looked) == 1


def test_a_caller_delayed_before_the_lock_does_not_look_again(repo, monkeypatch):
    _seed(repo)
    SR.periodic_report(repo, deliver=True)
    looked = []
    monkeypatch.setattr(SS, "waiting_ids", lambda *a: looked.append(1) or [])
    start = CLOCK.wall()
    ticks = [start]

    class Slow:
        def wall(self):
            return ticks[0]

    monkeypatch.setattr(SR, "CLOCK", Slow())
    real = SS.locked

    @contextlib.contextmanager
    def after_another(path):
        # this caller was held up for over one interval while another one looked
        ticks[0] = start + Config.load(path).scheduler.tick_min_interval_s + 5
        SS.save(path, {**SS.load(path), "looked_at": ticks[0]})
        with real(path) as held:
            yield held

    monkeypatch.setattr(SS, "locked", after_another)
    ST.lazy(repo, via="brief", agent="lead")
    assert looked == []
