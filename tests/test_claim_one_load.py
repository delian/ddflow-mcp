"""A claim reads and folds the event log once (B71603d3742: four folds and a fifth read, 40 s of every
claim on a log of 380,000 events), and still decides from every event there is when it writes."""

from __future__ import annotations

import importlib
import json
import threading
import time

import pytest
from _cli_helpers import run_cli_here, run_setup
from _templates import installed_project
from conftest import run_cli
from test_write_single_load import ME, Cost

from ddflow.api import controllers, waves
from ddflow.core import model
from ddflow.infra.log import EventLog, contention
from ddflow.services import leases as L
from ddflow.services import logview as LV

CL = importlib.import_module(
    "ddflow.api.lifecycle.claim"
)  # the package has a function of that name


@pytest.fixture
def proj(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_AGENT", ME)
    installed_project(repo)
    run_setup(
        repo,
        ["phase", "add", "P1", "--title", "one"],
        ["task", "add", "T1", "--phase", "P1", "--title", "T1", "--globs", "a.py"],
        ["task", "add", "T2", "--phase", "P1", "--title", "T2", "--globs", "a.py,b.py"],
        ["task", "add", "T3", "--phase", "P1", "--title", "T3", "--globs", "c.py"],
        # the first lease of a project builds its lease snapshot from the log
        ["task", "add", "T0", "--phase", "P1", "--title", "T0", "--globs", "z.py"],
        ["claim", "T0", "--no-worktree"],
        ["release", "T0"],
    )
    return repo


def _claim(repo, item: str, *args: str, agent: str = ME):
    return run_cli_here(repo, "--json", "claim", item, *args, agent=agent)


def _holders(repo) -> dict[str, str]:
    items = model.fold(EventLog(repo, "r").read_all(), strict=False).items
    return {i: it.lease.holder for i, it in items.items() if it.lease}


@pytest.mark.parametrize("worktree", [True, False], ids=["worktree", "no-worktree"])
def test_a_claim_reads_and_folds_the_log_once(proj, monkeypatch, worktree):
    cost = Cost(proj, monkeypatch)
    code, out, err = _claim(proj, "T1", *([] if worktree else ["--no-worktree"]))
    assert code == 0, out + err
    assert (cost.reads, cost.folds, cost.locked) == (1, 1, 0)
    assert _holders(proj) == {"T1": ME}


def test_what_follows_a_command_that_wrote_goes_on_with_the_same_load(proj, monkeypatch):
    """The wave tags and the controller's sign of life each loaded the log again after a claim."""
    monkeypatch.setenv("DDFLOW_WAVES_AUTO_STAMP", "true")
    monkeypatch.setenv("DDFLOW_CONTROLLERS_RECORD", "on")
    # the lease snapshot of the project under this config
    assert run_cli(proj, "claim", "T0", "--no-worktree", agent=ME)[0] == 0
    ran = []

    def spied(name, real):
        return lambda *a, **k: ran.append(name) or real(*a, **k)

    monkeypatch.setattr(waves, "restamp", spied("restamp", waves.restamp))
    monkeypatch.setattr(controllers, "touch", spied("touch", controllers.touch))
    cost = Cost(proj, monkeypatch)
    code, out, err = _claim(proj, "T3", "--no-worktree")
    assert code == 0, out + err
    assert (cost.reads, cost.folds, cost.locked) == (1, 1, 0)
    assert {"restamp", "touch"} <= set(ran), "both were at work"


def test_a_refused_claim_reads_and_folds_it_once_too(proj, monkeypatch):
    assert run_cli(proj, "claim", "T2", agent="lane-b")[0] == 0
    cost = Cost(proj, monkeypatch)
    code, _out, err = _claim(proj, "T1")
    assert code == 3 and "lane-b" in err
    assert (cost.reads, cost.folds, cost.locked) == (1, 1, 0)


def test_the_fix_task_of_a_bug_is_claimed_with_one_load(proj, monkeypatch):
    assert (
        run_cli(proj, "bug", "found", "--id", "B1", "--summary", "x breaks", "--globs", "x.py")[0]
        == 0
    )
    cost = Cost(proj, monkeypatch)
    code, out, err = _claim(proj, "B1")
    assert code == 0, out + err
    assert json.loads(out)["bug"] == "B1" and (cost.reads, cost.folds) == (1, 1)


def _meanwhile(monkeypatch, do) -> list:
    """``do()`` once, when a claim has loaded the log and has not asked for the lock yet."""
    real, done = L._prejudge, []

    def prejudge(*a, **k):
        if not done:
            done.append(do())
        return real(*a, **k)

    monkeypatch.setattr(L, "_prejudge", prejudge)
    return done


def _other_process_claims(proj):
    def do():
        code, out, err = run_cli(proj, "claim", "T2", agent="lane-b")
        assert code == 0, out + err
        return code

    return do


def test_a_claim_another_process_made_since_the_load_is_seen(proj, monkeypatch):
    """T2 holds a.py too. Its claim lands in another shard, from another process, between this
    claim's one load and its lock."""
    done = _meanwhile(monkeypatch, _other_process_claims(proj))
    code, _out, err = _claim(proj, "T1")
    assert done and code == 3 and "lane-b" in err
    assert _holders(proj) == {"T2": "lane-b"}


def test_without_the_look_for_newer_events_both_would_hold_the_file(proj, monkeypatch):
    """What the test before this one proves: it is that look which refuses."""
    monkeypatch.setattr(LV._View, "catch_up", lambda self, log: True)
    _meanwhile(monkeypatch, _other_process_claims(proj))
    assert _claim(proj, "T1", "--no-worktree")[0] == 0
    assert _holders(proj) == {"T1": ME, "T2": "lane-b"}


def test_an_item_taken_since_the_load_is_not_claimed_again(proj, monkeypatch):
    done = _meanwhile(monkeypatch, lambda: run_cli(proj, "claim", "T1", agent="lane-b")[0])
    code, _out, err = _claim(proj, "T1")
    assert done == [0] and code == 3 and "lane-b" in err


def test_an_item_finished_since_the_load_is_not_claimed_again(proj, monkeypatch):
    def finish():
        EventLog(proj, "lane-b").append("item.completed", "T1", {"forced": True, "sha": "abc1234"})
        return True

    done = _meanwhile(monkeypatch, finish)
    code, _out, err = _claim(proj, "T1")
    assert done and code == 3 and "already done" in err, err
    assert "T1" not in _holders(proj)


def test_what_the_item_was_before_the_claim_is_still_told(proj):
    """The state goes on with the claim's own events: what is said of the time before is kept."""
    assert run_cli(proj, "claim", "T1", agent=ME)[0] == 0
    assert run_cli(proj, "pause", "T1", "--note", "half way", agent=ME)[0] == 0
    code, out, err = _claim(proj, "T1")
    assert code == 0 and "half way" in json.dumps(json.loads(out).get("paused")), out + err
    assert run_cli(proj, "abandon", "T3", "--reason", "not now", agent=ME)[0] == 0
    code, out, err = _claim(proj, "T3")
    assert code == 0 and "not now" in json.loads(out)["restarted_abandoned"], out + err


def test_the_inner_claim_loads_once_and_tells_a_slow_one_too(proj, monkeypatch):
    """`recover adopt` calls it past `claim`, after loads of its own to judge the tree."""
    (proj / ".ddflow" / "config.toml").open("a").write("\n[log]\nlock_wait_notice_s = 1\n")
    assert run_cli(proj, "claim", "T0", "--no-worktree", agent=ME)[0] == 0  # its lease snapshot
    _meanwhile(monkeypatch, lambda: time.sleep(1.2))
    cost = Cost(proj, monkeypatch)
    out = CL._claim_once(proj, "T1", no_worktree=True, agent=ME)
    assert out.ok, out.reason
    assert (cost.reads, cost.folds, cost.locked) == (1, 1, 0)
    assert out.data["took"]["steps"]["lease"] >= 1.2


def test_a_slow_claim_says_where_its_time_went(proj, monkeypatch):
    (proj / ".ddflow" / "config.toml").open("a").write("\n[log]\nlock_wait_notice_s = 1\n")
    _meanwhile(monkeypatch, lambda: (time.sleep(1.2), EventLog(proj, "lane-b").append(
        "session.note", "s", {"text": "x"})))  # fmt: skip
    code, out, err = _claim(proj, "T1", "--no-worktree")
    assert code == 0, out + err
    took = json.loads(out)["took"]
    assert took["total_s"] >= 1.2 and took["steps"]["lease"] >= 1.2
    assert abs(sum(took["steps"].values()) - took["total_s"]) < 0.3, "no time is left unexplained"
    assert took["lock_wait_s"] < 1 and "lease" in took["said"].split(",")[0]
    code, out, _err = run_cli_here(proj, "claim", "T3", "--no-worktree", agent=ME)
    assert code == 0 and "slow:" not in out, "a quick claim says nothing"


def test_a_slow_refusal_says_it_too(proj, monkeypatch):
    (proj / ".ddflow" / "config.toml").open("a").write("\n[log]\nlock_wait_notice_s = 1\n")
    assert run_cli(proj, "claim", "T2", agent="lane-b")[0] == 0
    _meanwhile(monkeypatch, lambda: time.sleep(1.2))
    code, _out, err = run_cli_here(proj, "claim", "T1", agent=ME)
    assert code == 3 and "slow:" in err and "lease" in err


def test_a_claim_slow_only_in_its_approval_says_it_too(proj, monkeypatch):
    """The step after a refusal is timed by the same clock and held to the same limit."""
    (proj / ".ddflow" / "config.toml").open("a").write("\n[log]\nlock_wait_notice_s = 1\n")
    EventLog(proj, "lane-b").append("item.completed", "T1", {})
    asked = CL._claim_by_approval
    monkeypatch.setattr(CL, "_claim_by_approval", lambda *a: time.sleep(1.2) or asked(*a))
    out = CL.claim(proj, "T1", no_worktree=True, agent=ME)
    assert out.exit == 3 and "took" in out.data, (out.reason, out.data)
    assert out.data["took"]["steps"]["answer"] >= 1.2


def test_the_log_counts_what_a_write_waited_for(proj):
    log, other = EventLog(proj, ME), EventLog(proj, "lane-b")
    wrote = []

    def decide():
        if not wrote:  # another lane writes while this one decides
            wrote.append(other.append("session.note", "s", {"text": "x"}))
        return len(wrote)

    with contention() as waits:
        with log.decide_then_append(decide) as n:
            assert n == 1
        assert waits["again"] == 1 and 0 <= waits["wait_s"] < 1
        held, asked = threading.Event(), threading.Event()

        def hold():
            with other.transaction():
                held.set()
                asked.wait(5)
                time.sleep(0.4)

        t = threading.Thread(target=hold)
        t.start()
        held.wait(5)
        asked.set()
        log.append("session.note", "s", {"text": "y"})
        t.join()
        with log.transaction():
            pass
    assert waits["wait_s"] >= 0.3
