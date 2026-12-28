"""No `decide_then_append` door replays the log while the events lock is held
(Block-replay-doors-decide, a slice of Block-replay-remaining-doors).

`decide_then_append` runs its decision outside the lock and, when the log moved every time,
once more UNDER it. Here a writer appends during every read made without the lock, so that last
try is taken: it may apply what was appended, never read or fold the whole log again.
"""

from __future__ import annotations

import copy
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import run_cli
from test_log_catchup_doors import _Replays, _seed, _state

from ddflow.api import batch as BATCH
from ddflow.api import lane_assignment as LA
from ddflow.api import lane_foreign_ids as LF
from ddflow.api import rename as RENAME
from ddflow.api import schedule as SCHED
from ddflow.api import schedule_author as AUTHOR
from ddflow.api.gates import _execute as EXEC
from ddflow.api.knowledge import bug_close as CLOSE
from ddflow.api.knowledge import bug_void as VOID
from ddflow.api.knowledge import sessions as SESS
from ddflow.config import Config
from ddflow.core import watch as W
from ddflow.infra import worktree as WT
from ddflow.infra.log import EventLog
from ddflow.services import approval as APPROVAL
from ddflow.services import correct_batch as CB
from ddflow.services import logview as LV
from ddflow.services import schedule_tick as ST
from ddflow.services import session_mail as SM
from ddflow.services import watches as WATCHES
from ddflow.services.approvals import consume as CONSUME
from ddflow.services.approvals import question as QUESTION
from ddflow.services.lanes import chain_writes as CHAIN
from ddflow.services.lanes import owner as OW


def _log(repo: Path) -> EventLog:
    return EventLog(repo, "a")


def _canon():
    return CONSUME.Canon(verb="gate.skip.failed_review", agent="a")


def _approval(repo, monkeypatch):
    row = {"token_hash": "h"}
    verdict = APPROVAL.Verdict(True, "", row)
    monkeypatch.setattr(APPROVAL, "check", lambda *a, **k: verdict)
    return lambda: APPROVAL.use(_log(repo), _state(repo), "s", "d", "tok").ok


def _spend_each(repo, monkeypatch):
    return lambda: (
        not CB.spend_each(_log(repo), Config.load(repo), _canon(), "Q9", lambda st, stamp: [])[0].ok
    )


def _ask(repo, monkeypatch):
    return lambda: (
        QUESTION.file(_log(repo), Config.load(repo), agent="a", text="which one?", now=1000.0).id
    )


def _deliver(repo, monkeypatch):
    return lambda: QUESTION.deliver(_log(repo), "Q9", "a") is None


def _spend(repo, monkeypatch):
    return lambda: not CONSUME.spend(_log(repo), _canon(), "Q9").ok


def _batch(repo, monkeypatch):
    return lambda: BATCH.apply(repo, [{"id": "T2", "title": "batched"}], agent="a").exit == 0


def _rename(repo, monkeypatch):
    return lambda: RENAME.rename(repo, "T2", "T2new", agent="a").exit == 0


def _trigger(repo, monkeypatch):
    return lambda: SCHED.trigger_evaluate(repo, agent="a").exit in (0, 2)


def _lane_cfg(repo) -> None:
    path = repo / ".ddflow" / "config.toml"
    path.write_text(path.read_text() + "\n[lanes]\nchain_ledger = true\n")


def _lane_assign(repo, monkeypatch):
    _lane_cfg(repo)
    return lambda: LA.lane_assign(repo, "l1", "T2", agent="l1").exit == 0


def _foreign_id(repo, monkeypatch):
    return lambda: LF.lane_foreign_id(repo, "l1", "tmux", "pane", "p1", agent="l1").exit == 0


def _bug_invalid(repo, monkeypatch):
    _log(repo).append("bug.found", "B1", {"summary": "something"})
    probe = repo / "tests" / "test_x.py"
    probe.parent.mkdir(exist_ok=True)
    probe.write_text("def test_x():\n    pass\n")
    return lambda: (
        VOID.bug_invalid(repo, "B1", reason="not so", evidence="`pytest -q`", agent="a").exit == 0
    )


def _landed_close(repo, monkeypatch):
    _log(repo).append("bug.found", "B1", {"summary": "something"})
    head = WT.rev(repo, "HEAD")

    def run():
        cfg = Config.load(repo)
        CLOSE._record_fixed(repo, cfg, _log(repo), "B1", {"regression_test": "t"}, (head, ""))
        return True

    return run


def _session_end(repo, monkeypatch):
    sid = SESS.session_start(repo, agent="a").data["session"]
    return lambda: SESS.session_end(repo, sid, agent="a").exit == 0


def _mail(repo, monkeypatch):
    return lambda: SM._apply(_log(repo), Config.load(repo), lambda d, rows: True)


def _watch(repo, monkeypatch):
    env = SimpleNamespace(cfg=Config.load(repo), log=_log(repo), via="tick", repo=repo)
    watch = W.Watch("w1", {"kind": "file", "path": "v.txt"})
    return lambda: WATCHES._observe(env, watch, ("1.0", ""), 1000.0).state == "baseline"


def _watch_changed(repo, monkeypatch):
    env = SimpleNamespace(cfg=Config.load(repo), log=_log(repo), via="tick", repo=repo)
    watch = W.Watch("w1", {"kind": "file", "path": "v.txt"})
    WATCHES._observe(env, watch, ("0.9", ""), 500.0)
    return lambda: WATCHES._observe(env, watch, ("1.0", ""), 1000.0).state == "changed"


def _tick_env(repo):
    return ST.TickEnv(repo, Config.load(repo), _log(repo), clock=None)


def _tick_claim(repo, monkeypatch):
    return lambda: ST._claim(_tick_env(repo), "j1", "k1", "2026-01-01T00:00:00Z", 1000.0) == ""


def _tick_resume(repo, monkeypatch):
    job = SimpleNamespace(removed=False, paused_until="1970-01-01T00:00:00Z", paused_by="a")
    _log(repo).append("schedule.defined", "j1", {"cadence": "every 1d"})
    pass_ = SimpleNamespace(
        env=_tick_env(repo), st=SimpleNamespace(schedules={"j1": job}), now=1000.0
    )

    def run():
        ST._resume(pass_)
        return True

    return run


def _pause_job(repo, monkeypatch):
    _log(repo).append("schedule.defined", "j1", {"cadence": "every 1d"})
    return lambda: AUTHOR.pause(repo, "j1", until="2999-01-01T00:00:00Z", agent="a").exit == 0


def _ci_interrupted(repo, monkeypatch):
    it = _state(repo).items["T2"]
    ev = {"started_tree_sha": "abc", "tail": "CI was interrupted before a verdict"}

    def run():
        EXEC._record_interrupted_ci(
            _log(repo), Config.load(repo), repo, it, ev, "cut", gates=None, forced=False
        )
        return True

    return run


def _here():
    from ddflow.infra import procowner as PO

    return PO.Instance("s1", PO.boot_id(), PO.pid_namespace(), PO.hostname(), os.getpid(), "")


def _record_owner(repo, monkeypatch):
    here = _here()
    return lambda: OW.record_claim(_log(repo), Config.load(repo), "l1", here) is not None


def _adopt_owner(repo, monkeypatch):
    here = _here()
    return lambda: OW.adopt(_log(repo), Config.load(repo), "l1", here).ok


def _terminals(repo, monkeypatch):
    def run():
        CHAIN.record_terminals(
            _log(repo), [("item.abandoned", "T2", {"reason": "r"})], chain_ledger=True
        )
        return True

    return run


DOORS = [
    _approval,
    _spend_each,
    _ask,
    _deliver,
    _spend,
    _batch,
    _rename,
    _trigger,
    _lane_assign,
    _foreign_id,
    _bug_invalid,
    _landed_close,
    _session_end,
    _mail,
    _watch,
    _watch_changed,
    _tick_claim,
    _tick_resume,
    _pause_job,
    _ci_interrupted,
    _record_owner,
    _adopt_owner,
    _terminals,
]


@pytest.mark.parametrize("scenario", DOORS, ids=lambda f: f.__name__.strip("_"))
def test_door_never_replays_the_log_under_the_lock(repo, monkeypatch, scenario):
    _seed(repo)
    run_cli(repo, "init")
    door = scenario(repo, monkeypatch)
    replays = _Replays(repo, monkeypatch)
    assert door()
    assert replays.free, "the door read nothing outside the lock"
    assert replays.held == []


def test_view_events_is_the_whole_log_after_an_append(repo):
    _seed(repo)
    with LV.log_view():
        before = LV.view_events(_log(repo))
        EventLog(repo, "other").append("session.note", "n", {"text": "later"})
        after = LV.view_events(_log(repo))
    assert [e.id for e in after[: len(before)]] == [e.id for e in before]
    assert after[-1].subject == "n" and len(after) > len(before)


def test_a_line_damaged_after_the_view_was_made_is_still_refused(repo):
    _seed(repo)
    log = _log(repo)
    with LV.log_view():
        LV.strict_view(log)
        with next(iter(log.shards())).open("a") as shard:
            shard.write("not an event\n")
        EventLog(repo, "other").append("session.note", "n", {"text": "later"})
        with pytest.raises(ValueError, match="unparseable"):
            LV.strict_view(log)
        assert ST.read_state(log) is None


def test_a_delivered_row_does_not_move_with_an_outer_view(repo, monkeypatch):
    _seed(repo)
    log = _log(repo)
    ask = QUESTION.file(log, Config.load(repo), agent="a", text="which one?", now=1000.0).id
    log.append("ask.answered", ask, {"id": ask, "outcome": "approved", "answer": "x", "by": "op"})
    monkeypatch.setattr(QUESTION, "undelivered", lambda row: True)
    with LV.log_view():
        row = QUESTION.deliver(log, ask, "a")
        taken = copy.deepcopy(row)
        LV.view_state(log)  # applies the `ask.consumed` that `deliver` appended
    assert row == taken and not row["consumed"]
