"""A lane that ends its turn with its item unfinished is asked once to finish or to record what it
waits for (DX-dispatch-nudge-stop-door; operator, Qa13c884fcd: "ask an unfinished lane once, off by
default"). The payload is Claude Code's own recorded one, sent through the hook command. A subagent
is matched by the name it claimed its lease with (`services.hook_callers`), or not at all."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from _cli_helpers import run_cli
from _templates import installed_project

from ddflow.api import setup as API
from ddflow.config import Config
from ddflow.core import continuation as C
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import claudehooks as CH
from ddflow.services import harnessreg as HR
from ddflow.services import hook_callers as HC
from ddflow.services import hookwriters as HW
from ddflow.services import upgrade_plan as UP
from ddflow.services import waiting as WG

GOVERNS = ("ddflow/api/setup/hooks_continuation.py",)
ROOT = Path(__file__).resolve().parents[1]
STOPPED = ROOT / "tests" / "fixtures" / "harness" / "claude" / "subagent_stop.json"
KEY = "continuation.unfinished_lane"
LANE = "lane-a"


@pytest.fixture
def proj(repo, monkeypatch, tmp_path):
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    installed_project(repo, ["task", "add", "L-1", "--title", "work", "--globs", "src/x/*.py"])
    run_cli(repo, "config", KEY, "once", "--local")
    code, out, err = run_cli(repo, "claim", "L-1", "--no-worktree", agent=LANE)
    assert code == 0, out + err
    HC.learn(repo, "sub-1", f"ddflow --agent {LANE} claim L-1")
    return repo


def ends(repo, sub="sub-1", *extra, **kw):
    """(the reply, stderr) of a subagent's stop."""
    raw = {**json.loads(STOPPED.read_text())["stdin"], "agent_id": sub, **kw}
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), "hooks", "run", "subagent_stop",
         "--harness", "claude", *extra],
        input=json.dumps(raw), capture_output=True, text=True, cwd=repo, timeout=300,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )  # fmt: skip
    assert p.returncode == 0, p.stderr
    return (json.loads(p.stdout) if p.stdout.strip() else {}), p.stderr


def events(repo):
    return sum(len(f.read_text().splitlines()) for f in (repo / ".ddflow/events").glob("*.jsonl"))


def test_an_unfinished_lane_is_asked_once(proj):
    before = events(proj)
    got, _ = ends(proj)
    assert got["decision"] == "block"
    assert "L-1" in got["reason"] and f"--agent {LANE} pause L-1" in got["reason"]
    assert f"--agent {LANE} session decline" in got["reason"]
    assert ends(proj)[0] == {}, "the same stop again is not asked again"
    assert events(proj) == before, "asking records nothing in the project's log"


def test_off_is_the_default_and_asks_nobody(proj):
    run_cli(proj, "config", KEY, "off", "--local")
    assert ends(proj)[0] == {}
    assert Config().continuation.unfinished_lane == "off"


def test_continuation_switched_off_asks_nobody(proj):
    run_cli(proj, "config", "continuation.mode", "off", "--local")
    assert ends(proj)[0] == {}


def test_a_stop_that_follows_a_forced_continuation_is_let_go(proj):
    assert ends(proj, stop_hook_active=True)[0] == {}


@pytest.mark.parametrize("sub", ["never-seen", ""])
def test_a_subagent_that_cannot_be_matched_is_let_go(proj, sub):
    assert ends(proj, sub)[0] == {}


def test_a_lane_that_holds_nothing_is_let_go(proj):
    assert run_cli(proj, "pause", "L-1", "--note", "waits for a file", agent=LANE)[0] == 0
    assert ends(proj)[0] == {}


def test_a_lane_that_said_what_it_waits_for_is_let_go(proj):
    code, out, err = run_cli(proj, "session", "decline", "my gate run wakes me", agent=LANE)
    assert code == 0, out + err
    assert ends(proj)[0] == {}


def test_a_lane_with_a_question_to_the_operator_is_let_go(proj):
    code, out, err = run_cli(proj, "approvals", "question", "Which way?", agent=LANE)
    assert code == 0, out + err
    assert ends(proj)[0] == {}


def test_a_lane_whose_gate_runs_is_let_go(proj, monkeypatch):
    monkeypatch.setattr("ddflow.services.gates.running.running_since", lambda _r: lambda _i: 1.0)
    raw = json.dumps({**json.loads(STOPPED.read_text())["stdin"], "agent_id": "sub-1"})
    run = lambda: API.hooks(  # noqa: E731
        proj, action="run", event="subagent_stop", harness="claude", stdin=raw
    )
    assert run().data["stdout"] == ""
    monkeypatch.setattr("ddflow.services.gates.running.running_since", lambda _r: lambda _i: 0.0)
    assert "block" in run().data["stdout"]


def test_a_lane_queued_for_another_lanes_files_is_let_go(proj):
    """It holds L-1 and asked for one file more, which lane-b holds: that wait is on record."""
    run_cli(proj, "task", "add", "B-1", "--title", "other", "--globs", "src/z/*.py")
    assert run_cli(proj, "claim", "B-1", "--no-worktree", agent="lane-b")[0] == 0
    out = run_cli(proj, "update", "L-1", "--add-globs", "src/z/a.py", agent=LANE)
    st = fold(EventLog(proj).read_all(), strict=False)
    waits = [(w.item, w.holder) for w in WG.waiters(st, Config.load(proj), time.time())]
    assert waits == [("L-1", LANE)], out
    assert ends(proj)[0] == {}
    assert run_cli(proj, "release", "B-1", agent="lane-b")[0] == 0
    assert ends(proj)[0]["decision"] == "block", "the wait is over"


def test_a_lane_whose_own_job_runs_is_let_go(proj, monkeypatch):
    """`ddflow job run`: the supervisor resumes the lane when the job ends."""
    monkeypatch.setattr(
        "ddflow.services.lanes.jobwait.own_live_jobs",
        lambda _jobs, item, lane: ["job"] if (item, lane) == ("L-1", LANE) else [],
    )
    raw = json.dumps({**json.loads(STOPPED.read_text())["stdin"], "agent_id": "sub-1"})

    def reply():
        out = API.hooks(
            proj, action="run", event="subagent_stop", harness="claude", stdin=raw, dry_run=True
        )
        return out.data["stdout"]

    assert reply() == ""
    monkeypatch.setattr("ddflow.services.lanes.jobwait.own_live_jobs", lambda *_a: [])
    assert "block" in reply()


def test_a_refused_claim_makes_no_other_item_its_own(proj):
    """`--agent lane-a claim B-1`, which lane-b holds: refused. L-1 is not this subagent's work,
    though it is held under the name that it used."""
    run_cli(proj, "task", "add", "B-1", "--title", "other", "--globs", "src/z/*.py")
    assert run_cli(proj, "claim", "B-1", "--no-worktree", agent="lane-b")[0] == 0
    assert run_cli(proj, "claim", "B-1", "--no-worktree", agent=LANE)[0] != 0
    HC.learn(proj, "sub-9", f"ddflow --agent {LANE} claim B-1")
    assert ends(proj, "sub-9")[0] == {}
    assert ends(proj)[0]["decision"] == "block", "the lane itself is still asked"


@pytest.mark.parametrize(
    "line",
    [
        f"ddflow --agent {LANE} heartbeat L-1",
        f"cd /x && ddflow --agent={LANE} claim L-1 --no-worktree --note 'go on'",
        f"ddflow --agent {LANE} --repo /x claim --note n L-1",
    ],
)
def test_the_item_is_read_from_a_claim_or_a_renewal_however_written(proj, line):
    (proj / ".ddflow" / "local" / HC.ITEMS).unlink()  # only this one names it
    HC.learn(proj, "sub-3", line)
    assert "L-1" in ends(proj, "sub-3")[0]["reason"]


def test_an_item_that_two_subagents_named_is_nobodys_for_certain(proj):
    """sub-9's claim may have failed (`--bad-flag`): a hook sees a command before it runs. Neither
    is asked then: which of them works on the item cannot be told."""
    HC.learn(proj, "sub-9", f"ddflow --agent {LANE} claim L-1 --bad-flag")
    assert ends(proj, "sub-9")[0] == {} and ends(proj)[0] == {}


def test_another_name_or_another_item_makes_no_doubt(proj):
    HC.learn(proj, "sub-8", "ddflow --agent lane-z claim L-1")  # refused: lane-a has it
    HC.learn(proj, "sub-9", f"ddflow --agent {LANE} claim L-7")
    assert ends(proj, "sub-8")[0] == {} and ends(proj, "sub-9")[0] == {}
    assert ends(proj)[0]["decision"] == "block"


def test_a_renewal_that_names_no_item_is_not_enough(proj):
    HC.learn(proj, "sub-4", f"ddflow --agent {LANE} heartbeat")
    assert HC.name_of(proj, "sub-4") == LANE and ends(proj, "sub-4")[0] == {}


def test_what_an_older_ddflow_kept_of_a_subagent_names_no_item(proj):
    kept = proj / ".ddflow" / "local" / HC.NAME
    kept.write_text(json.dumps({"sub-5": LANE}))
    assert HC.name_of(proj, "sub-5") == LANE and ends(proj, "sub-5")[0] == {}


def test_the_other_lanes_item_is_not_its_own(proj):
    HC.learn(proj, "sub-2", "ddflow --agent lane-b claim L-9")
    assert ends(proj, "sub-2")[0] == {}


def test_another_item_of_the_same_lane_is_asked_for_too(proj):
    assert ends(proj)[0]
    run_cli(proj, "task", "add", "L-2", "--title", "more", "--globs", "src/y/*.py")
    assert run_cli(proj, "claim", "L-2", "--no-worktree", agent=LANE)[0] == 0
    HC.learn(proj, "sub-1", f"ddflow --agent {LANE} claim L-2")
    assert "L-2" in ends(proj)[0]["reason"]
    assert ends(proj)[0] == {}


def test_a_state_that_cannot_be_kept_asks_nothing(proj):
    """It could not know that it had asked, and would ask at every stop."""
    d = proj / ".ddflow" / "local" / "continuation"
    d.parent.mkdir(parents=True, exist_ok=True)
    d.write_text("a file where the directory goes")
    got, err = ends(proj)
    assert got == {} and "unfinished" in err


def test_a_damaged_state_asks_nothing(proj):
    assert ends(proj)[0]
    (kept,) = (proj / ".ddflow" / "local" / "continuation").glob("*sub-1*.json")
    kept.write_text("{")
    got, err = ends(proj)
    assert got == {} and "unfinished" in err and "could not be read" in err
    assert kept.read_text() == "{", "it is left for a person to look at"


def test_a_dry_run_shows_the_reply_and_forgets_it(proj):
    assert ends(proj, "sub-1", "--dry-run")[0]["decision"] == "block"
    assert ends(proj)[0]["decision"] == "block"


def test_a_payload_that_is_not_json_is_let_go(proj):
    out = API.hooks(proj, action="run", event="subagent_stop", harness="claude", stdin="not json")
    assert out.exit == 0 and out.data["stdout"] == ""


def test_only_a_harness_that_says_so_has_the_event():
    assert [h.id for h in HR.load() if h.hooks and "subagent_stop" in h.hooks.events] == ["claude"]


def test_the_decision_is_pure_and_bounded():
    inp = C.Inputs(mode="auto", held=("L-1",), lane=LANE)
    assert C.ask_unfinished(inp).forced and C.ask_unfinished(inp).item == "L-1"
    for kw in (
        {"mode": "off"}, {"mode": "ask"}, {"held": ()}, {"loop_guard_active": True},
        {"loop_guard_active": True, "loop_guard": "count"}, {"waiting": ("Q1",)},
        {"declined": "my gate wakes me"}, {"quota_pause": "5h at 97%"},
    ):  # fmt: skip
        assert not C.ask_unfinished(C.Inputs(**{**vars(inp), **kw})).forced, kw


# -- the hook row: there only while the setting is on --------------------------------------------


def row():
    return CH.spec("claude", "subagent-stop")


def settings(repo):
    f = repo / ".claude" / "settings.json"
    return json.loads(f.read_text()).get("hooks", {}) if f.is_file() else {}


def test_install_writes_the_row_only_while_the_setting_is_on(proj):
    HW.apply(proj, HR.get("claude"), "install")
    (group,) = settings(proj)["SubagentStop"]
    assert "hooks run subagent_stop --harness claude" in group["hooks"][0]["command"]
    assert "async" not in group["hooks"][0], "its reply is a decision"
    run_cli(proj, "config", KEY, "off", "--local")
    HW.apply(proj, HR.get("claude"), "install")
    assert "SubagentStop" not in settings(proj) and "Stop" in settings(proj)


def test_with_the_setting_off_nobody_is_told_of_a_missing_hook(proj, monkeypatch):
    monkeypatch.setattr(UP.AD, "adopted_agents", lambda _repo: ["claude"])
    run_cli(proj, "config", KEY, "off", "--local")
    msgs = HW.apply(proj, HR.get("claude"), "install")
    assert all(msgs), "no empty line for the row left out"
    assert not any("SubagentStop" in m for m in msgs)
    assert CH.hook_drift_lines(proj, {"claude"}) == []
    assert not [s for s, _on, _w in HW.state(proj, HR.get("claude")) if s.name == "subagent-stop"]
    assert not CH.wanted(proj, row())
    planned = lambda: [i["id"] for i in UP.hook_items(proj) if "subagent" in i["id"]]  # noqa: E731
    assert planned() == []
    run_cli(proj, "config", KEY, "once", "--local")
    assert planned() == ["hooks:missing:claude:subagent-stop"]
    assert "1 harness hook(s)" in CH.hook_drift_lines(proj, {"claude"})[0]


@pytest.mark.parametrize("act", ["flag", "harness"])
def test_uninstall_does_not_speak_of_a_row_that_was_never_wanted(proj, act):
    run_cli(proj, "config", KEY, "off", "--local")
    how = {"claude": True} if act == "flag" else {"harness": "claude"}
    for action in ("install", "uninstall", "uninstall"):
        out = API.hooks(proj, action=action, **how)
        assert "SubagentStop" not in out.data["message"], action


def test_uninstall_removes_it_whatever_the_setting_says(proj):
    HW.apply(proj, HR.get("claude"), "install")
    run_cli(proj, "config", KEY, "off", "--local")
    HW.apply(proj, HR.get("claude"), "uninstall")
    assert "SubagentStop" not in settings(proj)
