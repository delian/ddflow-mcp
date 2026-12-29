"""`ddflow delta`: what changed since a time, in one call, as named sections (AE-delta-report).

A control session made five commands and parsed the event files by hand; the periodic status
report (D-periodic-status-report) needs the same content as data it can template.
"""

from __future__ import annotations

import importlib
import os

from _cli_helpers import run_setup
from conftest import run_cli
from helpers import tool_json

from ddflow.adapters import proc as P
from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.core import clock
from ddflow.core import recovery_plan as RP
from ddflow.infra.log import EventLog
from ddflow.surfaces.mcp import Server
from ddflow.surfaces.tools.family_schema import family_listing

DR = importlib.import_module("ddflow.api.reporting.delta")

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


def _bug(repo, severity, summary):
    code, out, err = run_cli(repo, *_filing(severity, summary))
    assert code == 0, (out, err)


def _bugs(repo, *bugs):
    """`_bug` of each (severity, summary), all in one process."""
    run_setup(repo, *[_filing(severity, summary) for severity, summary in bugs])


def _filing(severity, summary):
    return ["bug", "found", "--summary", summary, "--severity", severity, "--no-task"]


def _rpc(method, **params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def _view(repo, **arguments):
    reply = Server(repo).handle(_rpc("tools/call", name="ddflow_view", arguments=arguments))
    return tool_json(reply["result"])


def _seed(repo):
    run_setup(  # one process for the whole seed
        repo,
        ["init"],
        ["task", "add", "X", "--title", "X fixture", "--globs", "f.py"],
        ["--agent", "holder", "claim", "X", "--no-worktree"],
        _filing("critical", "boom crit"),
    )


def _sections(out):
    return {s["id"]: s for s in out.data["sections"]}


def _now_iso():
    return clock.iso_at(CLOCK.wall())


def test_every_section_is_data_in_a_stable_order(repo):
    _seed(repo)
    out = DR.delta_report(repo, since="1h")
    assert out.exit == 0, out.reason
    assert [s["id"] for s in out.data["sections"]] == ORDER
    for s in out.data["sections"]:
        assert set(s) >= {"id", "title", "status", "reason", "needs_person", "data", "lines"}
        assert s["status"] in ("ok", "unavailable"), s
    by = _sections(out)
    assert by["bugs"]["data"]["new_by_severity"]["critical"] == 1
    assert [b["severity"] for b in by["bugs"]["data"]["new"]] == ["critical"]
    assert any(ln["name"] == "holder" and ln["item"] == "X" for ln in by["lanes"]["data"]["live"])
    assert by["progress"]["data"]["claimed"] == ["X"]
    assert by["progress"]["data"]["open"]["running"] == 1
    assert out.data["since"].endswith("Z")


def test_since_excludes_what_happened_before_it(repo):
    _seed(repo)
    mark = _now_iso()
    _bug(repo, "low", "later bug")
    out = DR.delta_report(repo, since=mark)
    by = _sections(out)
    assert [b["severity"] for b in by["bugs"]["data"]["new"]] == ["low"]
    assert by["bugs"]["data"]["new_by_severity"]["critical"] == 0
    assert by["bugs"]["data"]["open_by_severity"]["critical"] == 1  # still open, not new
    assert by["progress"]["data"]["claimed"] == []


def test_completed_items_are_progress(repo):
    _seed(repo)
    log = EventLog(repo, "holder")
    log.append("item.completed", "X", {})
    by = _sections(DR.delta_report(repo, since="1h"))
    assert by["progress"]["data"]["completed"] == ["X"]


def test_a_question_waits_on_a_person_and_is_counted(repo):
    _seed(repo)
    code, out, err = run_cli(repo, "approvals", "question", "which colour?", agent="holder")
    assert code == 0, (out, err)
    res = DR.delta_report(repo, since="1h")
    by = _sections(res)
    assert by["approvals"]["needs_person"] is True
    assert by["approvals"]["data"]["count"] == 1
    assert by["digest"]["data"]["operator"] >= 1
    assert "approvals" in res.data["needs_person"]


def test_cost_is_unavailable_when_unmeasured_never_zero(repo):
    _seed(repo)
    cost = _sections(DR.delta_report(repo, since="1h"))["cost"]
    assert cost["status"] == "unavailable"
    assert cost["data"]["usd"] is None
    assert "cost" in cost["reason"]
    EventLog(repo, "holder").append("lane.ended", "X", {"cost_usd": 1.25, "class": "ok"})
    EventLog(repo, "holder").append("lane.ended", "X", {"cost_usd": None, "class": "ok"})
    cost = _sections(DR.delta_report(repo, since="1h"))["cost"]
    assert cost["status"] == "ok"
    assert cost["data"]["usd"] == 1.25
    assert cost["data"]["runs_unmeasured"] == 1


def test_sections_are_chosen_by_argument_and_by_config(repo):
    _seed(repo)
    out = DR.delta_report(repo, since="1h", sections="bugs,lanes")
    assert [s["id"] for s in out.data["sections"]] == ["bugs", "lanes"]
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text("utf-8") + '\n[delta]\nsections = "cost,nosuch"\n', "utf-8")
    out = DR.delta_report(repo, since="1h")
    by = _sections(out)
    assert list(by) == ["cost", "nosuch"]
    assert by["nosuch"]["status"] == "unavailable"
    assert "unknown section" in by["nosuch"]["reason"]


def test_a_section_that_cannot_be_read_says_so_and_the_rest_answer(repo, monkeypatch):
    _seed(repo)

    def boom(ctx):
        raise RuntimeError("no such luck")

    monkeypatch.setitem(DR.SECTIONS, "lanes", ("Lanes", boom))
    out = DR.delta_report(repo, since="1h")
    assert out.exit == 0
    by = _sections(out)
    assert by["lanes"]["status"] == "unavailable"
    assert "no such luck" in by["lanes"]["reason"]
    assert by["bugs"]["status"] == "ok"
    assert "Lanes: unavailable" in out.data["text"]


def test_a_process_failure_in_a_section_is_unavailable_too(repo, monkeypatch):
    _seed(repo)

    def boom(ctx):
        raise P.CalledProcessError(1, ["git"])

    monkeypatch.setitem(DR.SECTIONS, "lanes", ("Lanes", boom))
    by = _sections(DR.delta_report(repo, since="1h", sections="lanes"))
    assert by["lanes"]["status"] == "unavailable"


def test_the_default_window_is_the_knob(repo):
    _seed(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text("utf-8") + '\n[delta]\nsince = "2d"\n', "utf-8")
    out = DR.delta_report(repo)
    age = CLOCK.wall() - clock.epoch(out.data["since"])
    assert 2 * 86400 - 60 < age < 2 * 86400 + 60


def test_nothing_readable_is_could_not_run_not_success(repo):
    """B33d16087bc: it exited 0 when no requested section could be read."""
    run_cli(repo, "init")
    out = DR.delta_report(repo, since="1h", sections="cost,nosuch")
    assert out.exit == 2
    assert "unavailable" in out.reason
    assert [s["status"] for s in out.data["sections"]] == ["unavailable"] * 2
    code, text, err = run_cli(repo, "delta", "--since", "1h", "--sections", "cost")
    assert code == 2, err
    assert "Cost: unavailable" in text + err
    assert DR.delta_report(repo, since="1h", sections="cost,bugs").exit == 0


def test_the_text_for_a_fixed_since_does_not_move_with_the_clock(repo, monkeypatch):
    """Two surfaces read the clock at different moments and must answer alike."""
    _seed(repo)
    first = DR.delta_report(repo, since="2020-01-01", sections="bugs")
    later = CLOCK.wall() + 3600
    monkeypatch.setattr(CLOCK, "wall", lambda: later)
    second = DR.delta_report(repo, since="2020-01-01", sections="bugs")
    assert first.data["text"] == second.data["text"]


def test_a_since_longer_than_history_means_everything(repo):
    """Beeee35ee73: a huge duration crashed formatting a date before year 1."""
    run_cli(repo, "init")
    out = DR.delta_report(repo, since="99999999d", sections="bugs")
    assert out.exit == 0, out.reason
    assert out.data["since"].startswith("1970-01-01")


def test_a_since_in_the_future_is_a_failure(repo):
    """Beeee35ee73: it rendered a negative age instead."""
    run_cli(repo, "init")
    out = DR.delta_report(repo, since="2999-01-01")
    assert out.exit == 1
    assert "future" in out.reason


def test_a_bad_since_is_a_failure(repo):
    _seed(repo)
    out = DR.delta_report(repo, since="yesterday-ish")
    assert out.exit == 1
    assert "since" in out.reason


def test_the_text_is_small_and_names_what_it_cut(repo):
    _seed(repo)
    _bugs(repo, *[("low", f"bug number {n}") for n in range(12)])
    out = DR.delta_report(repo, since="1h")
    text = out.data["text"]
    assert "more" in text
    assert len(text.splitlines()) < 60
    # 13 bugs: the data is cut too, and counted
    data = _sections(out)["bugs"]["data"]
    assert (len(data["new"]), data["new_more"]) == (10, 3)
    assert len(DR.delta_report(repo, since="1h", full=True).data["text"].splitlines()) > len(
        text.splitlines()
    )


def test_it_folds_once_and_writes_nothing(repo, monkeypatch):
    _seed(repo)
    calls = []
    real = DR._load

    def counted(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(DR, "_load", counted)
    before = len(EventLog(repo, "reader").read_all())
    DR.delta_report(repo, since="1h")
    assert calls == [1]
    assert len(EventLog(repo, "reader").read_all()) == before


def test_the_cli_and_mcp_answer_it(repo):
    _seed(repo)
    code, out, err = run_cli(repo, "delta", "--since", "1h")
    assert code == 0, (out, err)
    assert "Bugs" in out and "critical" in out and "holder" in out
    code, out, err = run_cli(repo, "delta", "--since", "1h", "--sections", "bugs", "--json")
    assert code == 0, (out, err)
    assert '"new_by_severity"' in out

    # MCP: the listed door is the `ddflow_view` action; no tool of its own is listed.
    body = _view(repo, action="delta", since="1h", sections="bugs")
    assert [s["id"] for s in body["sections"]] == ["bugs"]
    listed = {t["name"]: t for t in family_listing()}
    assert "ddflow_delta" not in listed
    assert "delta" in listed["ddflow_view"]["inputSchema"]["properties"]["action"]["enum"]


def test_the_cut_hint_offers_full_only_where_full_can_lift_it(repo):
    _seed(repo)
    _bugs(repo, *[("low", f"bug number {n}") for n in range(8)])
    assert "more (--full)" in DR.delta_report(repo, since="1h").data["text"]
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text("utf-8") + "\n[output]\nallow_full = false\n", "utf-8")
    text = DR.delta_report(repo, since="1h", full=True).data["text"]
    assert "more ([delta].rows)" in text
    assert "--full" not in text


def test_what_needs_a_person_is_listed_first(repo, monkeypatch):
    """A cut list must keep the rows a person has to act on."""
    _seed(repo)
    _bug(repo, "low", "small one")
    sections = importlib.import_module("ddflow.api.reporting.delta_sections")
    actions = [
        RP.Action("clean", RP.SAFE_AUTO, "c", "nothing to lose"),
        RP.Action("ask", RP.OPERATOR, "a", "only a person can"),
    ]
    facts = RP.Facts(recoveries=(), dead=(), jobs=(), queue=(), attempts={}, kill_switch=False)
    monkeypatch.setattr(sections, "plan_actions", lambda *a, **k: (facts, [], actions))
    out = DR.delta_report(repo, since="1h")
    by = _sections(out)
    assert [a["item"] for a in by["recovery"]["data"]["actions"]] == ["ask", "clean"]
    assert by["recovery"]["needs_person"] is True
    assert "recovery" in out.data["needs_person"]
    assert [b["severity"] for b in by["bugs"]["data"]["new"]] == ["critical", "low"]


def test_an_id_list_is_cut_on_its_line_and_whole_in_the_data(repo):
    _seed(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text("utf-8") + "\n[delta]\nrows = 2\n", "utf-8")
    log = EventLog(repo, "holder")
    for n in range(4):
        log.append("item.completed", f"T{n}", {})
    out = DR.delta_report(repo, since="1h", sections="progress")
    assert "completed: T0, T1 +2 more" in out.data["text"]
    assert _sections(out)["progress"]["data"]["completed"] == ["T0", "T1", "T2", "T3"]
    assert (
        "completed: T0, T1, T2, T3"
        in DR.delta_report(repo, since="1h", sections="progress", full=True).data["text"]
    )


def test_the_log_is_read_once_for_every_section(repo, monkeypatch):
    """The lane ledger and the recovery guards each ask for the whole log again."""
    _seed(repo)
    reads = []
    real = EventLog.read_all

    def counted(self, *a, **k):
        reads.append(1)
        return real(self, *a, **k)

    before = len(reads)
    DR._load(repo, "reader")
    monkeypatch.setattr(EventLog, "read_all", counted)
    DR._load(repo, "reader")
    loading = len(reads) - before
    reads.clear()
    DR.delta_report(repo, since="1h")
    assert len(reads) <= loading + 1


def test_data_lists_are_cut_and_counted_and_full_lifts_it(repo):
    _seed(repo)
    for n in range(4):
        _bug(repo, "low", f"bug number {n}")
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text("utf-8") + "\n[delta]\ndata_rows = 2\n", "utf-8")
    bugs = _sections(DR.delta_report(repo, since="1h", sections="bugs"))["bugs"]
    assert [b["severity"] for b in bugs["data"]["new"]] == ["critical", "low"]
    assert bugs["data"]["new_more"] == 3
    assert bugs["data"]["new_by_severity"]["low"] == 4  # counts are of the whole list
    full = _sections(DR.delta_report(repo, since="1h", sections="bugs", full=True))["bugs"]
    assert len(full["data"]["new"]) == 5
    assert "new_more" not in full["data"]


def test_a_failed_run_older_than_the_kept_fires_is_still_reported(repo):
    """Bug: State keeps only each job's last FIRES_KEPT fires; the window must not."""
    run_cli(repo, "init")
    log = EventLog(repo, "holder")
    outcomes = ["interrupted", "unavailable"] + ["ran"] * 21
    for n, outcome in enumerate(outcomes):
        log.append("schedule.fire.finished", "nightly", {"key": f"k{n}", "outcome": outcome})
    jobs = _sections(DR.delta_report(repo, since="1h", sections="jobs"))["jobs"]["data"]
    assert sorted(f["outcome"] for f in jobs["failed"]) == ["interrupted", "unavailable"]


def test_a_fix_followed_by_a_reopen_is_still_counted(repo):
    run_cli(repo, "init")
    log = EventLog(repo, "holder")
    log.append("bug.found", "Bx", {"summary": "boom", "severity": "low"})
    log.append("bug.fixed", "Bx", {"regression_test": "t"})
    log.append("bug.reopened", "Bx", {"reason": "came back"})
    bugs = _sections(DR.delta_report(repo, since="1h", sections="bugs"))["bugs"]["data"]
    assert bugs["fixed"] == ["Bx"]
    assert bugs["open_by_severity"]["low"] == 1


def test_an_occurrence_that_later_ran_is_not_failed_by_its_cadence_record(repo):
    run_cli(repo, "init")
    log = EventLog(repo, "holder")
    for outcome in ("failed", "ran"):
        log.append("schedule.fire.finished", "nightly", {"key": "k1", "outcome": outcome})
        ok = outcome == "ran"
        evidence = {"key": "k1", "outcome": "ok" if ok else outcome}
        log.append("cadence.ran", "nightly", {"evidence": evidence, "result": outcome})
    jobs = _sections(DR.delta_report(repo, since="1h", sections="jobs"))["jobs"]["data"]
    assert jobs["failed"] == []


def test_a_failed_job_stays_listed_after_its_id_is_started_again(repo):
    run_cli(repo, "init")
    log = EventLog(repo, "holder")
    log.append("job.started", "J", {"pid": os.getpid()})
    log.append("job.ended", "J", {"exit_code": 3, "note": "broke"})
    log.append("job.started", "J", {"pid": os.getpid()})
    jobs = _sections(DR.delta_report(repo, since="1h", sections="jobs"))["jobs"]["data"]
    assert [(f["job"], f["outcome"]) for f in jobs["failed"]] == [("J", "exit 3")]


def test_a_running_job_is_not_counted_as_ended(repo):
    """Only a process that is over is "ended unrecorded"; a live one is neither that nor failed."""
    _seed(repo)
    code, out, err = run_cli(repo, "job", "add", "X", "--pid", str(os.getpid()), agent="holder")
    assert code == 0, (out, err)
    jobs = _sections(DR.delta_report(repo, since="1h", sections="jobs"))["jobs"]["data"]
    assert (jobs["unrecorded"], jobs["failed"]) == ([], [])
