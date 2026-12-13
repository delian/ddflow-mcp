"""The second slice of doors that never replay the log while the events lock is held
(Block-replay-doors-rest): record lifecycle and record writers, bug tags, cleanup, gate-skip
follow-up, grants, identity, importer, phase complete, batch gate, main reconfirm and pause.

Each door runs on a log that moves during every read made without the lock. Under the lock it
may look at what was appended, never read or fold the whole log again.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from conftest import run_cli
from test_log_catchup_doors import _Replays, _seed
from test_record_surface import NOTE

from ddflow.api import items as I
from ddflow.api import main_reconfirm as RECONFIRM
from ddflow.api import onboard as ONBOARD
from ddflow.api import record_lifecycle as LIFE
from ddflow.api import records as R
from ddflow.api import schedule as SCHED
from ddflow.api.knowledge import bug_tags as TAGS
from ddflow.api.lifecycle import leaving as LEAVE
from ddflow.api.rules.add import rule_add
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog
from ddflow.services import batchgate as BG
from ddflow.services import cleanup as CL
from ddflow.services import grants as GRANTS
from ddflow.services import identity as ID
from ddflow.services import importer_harness as HARNESS
from ddflow.services import phase_complete as PHASE
from ddflow.services.gates import skip_followup as SKIP
from ddflow.services.importer import Found
from ddflow.services.rules import Rule


def _state(repo: Path):
    return fold(EventLog(repo, "reader").read_all(), strict=False)


def _log(repo: Path) -> EventLog:
    return EventLog(repo, "a")


def _ok(out):
    assert out.exit == 0, out.reason
    return out


def _bug_tags(repo, door):
    _log(repo).append("bug.found", "B1", {"summary": "something"})
    return door(lambda: _ok(TAGS.set_tags(repo, "B1", ["x"], agent="a")))


def _note(repo, rid, title, body):
    fields = {"title": title, "body": body, "tags": [], "level": "low"}
    _ok(R.record_add(repo, NOTE, rid, fields, answer=None, agent="a"))


def _record_merge(repo, door):
    _note(repo, "n1", "Always use tabs", "tabs are indented with tab characters")
    _note(repo, "n2", "Deploy on fridays", "release trains leave friday evening")
    return door(
        lambda: _ok(LIFE.record_merge(repo, NOTE, ["n2"], into="n1", reason="r", agent="a"))
    )


def _record_split(repo, door):
    _note(repo, "n1", "Always use tabs", "tabs are indented with tab characters")
    parts = [
        "p1:title=Tabs only,body=indent with tab characters only",
        "p2:title=Spaces never,body=never indent with space characters",
    ]
    return door(
        lambda: _ok(LIFE.record_split(repo, NOTE, "n1", parts=parts, reason="r", agent="a"))
    )


def _update_definition(repo, door):
    _ok(
        R.record_add(
            repo,
            R.KINDS["risk"],
            "g1",
            {"title": "ship it"},
            answer=None,
            agent="a",
        )
    )
    return door(lambda: _ok(I.update(repo, "risk:g1", I.ItemEdit(title="ship it now"), agent="a")))


def _update_rule(repo, door):
    _ok(rule_add(repo, Rule(id="r-one", title="hold locks briefly", content="text"), agent="a"))
    return door(
        lambda: _ok(I.update(repo, "rule:r-one", I.ItemEdit(title="hold them less"), agent="a"))
    )


def _update_schedule(repo, door):
    spec = {
        "title": "sweep",
        "prompt": "sweep the floor",
        "cadence": {"every_days": 7},
        "action": {"kind": "note", "text": "x"},
    }
    _ok(SCHED.schedule_define(repo, "sweep", spec, agent="a"))
    return door(
        lambda: _ok(I.update(repo, "schedule:sweep", I.ItemEdit(title="sweep it"), agent="a"))
    )


def _main_reconfirm(repo, door):
    def claim():
        nonce, *_ = RECONFIRM._claim(repo, "a", "f" * 40, 3)
        assert nonce

    return door(claim)


def _pause(repo, door):
    return door(lambda: _ok(LEAVE.pause(repo, "T1", note="later", agent="a")))


def _stop(repo, door):
    return door(lambda: _ok(LEAVE.stop(repo, agent="a", auto=True, guard=lambda st: "")))


def _finished_tree(repo) -> None:
    run_cli(repo, "release", "T1", agent="a")
    _ok_cli(run_cli(repo, "claim", "T2", agent="a"))
    run_cli(repo, "release", "T2", agent="a")
    _log(repo).append("item.completed", "T2", {"sha": "abc"})


def _ok_cli(done):
    code, out, err = done
    assert code == 0, out + err


def _dispose_finished(repo, door):
    _finished_tree(repo)
    cfg, log = Config.load(repo), _log(repo)
    item = _state(repo).items["T2"]

    def dispose():
        got = CL.dispose_finished(repo, cfg, log, item)
        assert got.removed, got.reason

    return door(dispose)


def _drop_branch(repo, door):
    _finished_tree(repo)
    cfg, log = Config.load(repo), _log(repo)
    item = _state(repo).items["T2"]
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "remove", str(W.load_path(repo, item.worktree))],
        check=True,
        capture_output=True,
    )

    def drop():
        got = CL.dispose_finished(repo, cfg, log, item)
        assert got.removed, got.reason

    return door(drop)


def _cleanup_apply(repo, door):
    _finished_tree(repo)
    cfg, log = Config.load(repo), _log(repo)
    plan = CL.survey(repo, cfg, _state(repo))
    assert any(t.action == "remove" for t in plan.trees), [t.action for t in plan.trees]
    return door(lambda: CL.apply(repo, cfg, plan, log))


def _skip_followup(repo, door):
    cfg, log = Config.load(repo), _log(repo)
    cfg.gates.skip_followup = "auto"

    def file():
        filed, note = SKIP.file_for_skip(log, cfg, "T2", "critic")
        assert filed, note

    return door(file)


def _grant(repo, door):
    cfg, log = Config.load(repo), _log(repo)

    def grant():
        got = GRANTS.add(
            log,
            cfg,
            item="T2",
            gate="critic",
            kind="review_round",
            count=1,
            reason="one more round",
            requested_agent="",
            gates=["critic"],
        )
        assert got.id

    return door(grant)


def _rehome(repo, door):
    cfg = Config.load(repo)
    patch = pytest.MonkeyPatch()
    patch.setattr(ID, "bare_agent_id", lambda root: "a")
    patch.setattr(ID, "clone_suffix_since", lambda root: 1e12)
    patch.setattr(ID, "_tree_is_here", lambda *args: True)
    patch.setattr(
        ID,
        "_pre_upgrade",
        lambda cfg, st, bare, since: [
            i for i, it in st.items.items() if it.lease and it.lease.holder == bare
        ],
    )
    me = EventLog(repo, "a-suffixed")
    st = _state(repo)
    try:
        return door(
            lambda: _assert_equal(ID.rehome_pre_upgrade_leases(me, cfg, st, "derived"), ["T1"])
        )
    finally:
        patch.undo()


def _assert_equal(got, want):
    assert got == want


def _importer(repo, door):
    cfg, log = Config.load(repo), _log(repo)
    found = [Found("memory", "build-host", "build host", "notes.md", body="the host is shared")]

    def apply():
        said = HARNESS.apply(log, found, cfg=cfg)
        assert any(line.startswith("remembered") for line in said), said

    return door(apply)


def _phase_complete(repo, door):
    log = _log(repo)
    log.append("phase.added", "P2", {"title": "Phase two"})
    log.append("task.added", "T3", {"parent": "P2", "title": "T3", "globs": ["s/T3/*"]})
    log.append("item.completed", "T3", {"sha": "abc"})
    cfg = Config.load(repo)
    cfg.gates.phase_pipeline = []

    def complete():
        _ok(PHASE.complete(log, cfg, "P2"))

    return door(complete)


def _batch(repo, door):
    log, cfg = _log(repo), Config.load(repo)
    members = [{"item": "T1", "tip": "a" * 40, "paths": []}]
    other = [{"item": "T2", "tip": "b" * 40, "paths": []}]

    def lifecycle():
        BG.form(log, "b1", members, trigger="count", base_sha="0" * 40)
        BG.gate_started(log, "b1", gate="ci", tree_sha="t", command="pytest")
        BG.fan_out(
            log,
            cfg,
            "b1",
            gate="ci",
            outcome="passed",
            tree_sha="t",
            evidence={"command": "pytest -q", "exit_code": 0},
        )
        BG.culprit(log, "b1", member="T1", runs=1)
        BG.landed(log, "b1", sha="f" * 40)
        BG.form(log, "b2", other, trigger="count", base_sha="0" * 40)
        BG.dissolved(log, "b2", reason="given up")

    return door(lifecycle)


DOORS = [
    _bug_tags,
    _record_merge,
    _record_split,
    _update_definition,
    _update_rule,
    _update_schedule,
    _main_reconfirm,
    _pause,
    _stop,
    _dispose_finished,
    _drop_branch,
    _cleanup_apply,
    _skip_followup,
    _grant,
    _rehome,
    _importer,
    _phase_complete,
    _batch,
]


@pytest.mark.parametrize("scenario", DOORS, ids=lambda d: d.__name__.lstrip("_"))
def test_the_door_never_replays_the_log_under_the_lock(repo, monkeypatch, scenario):
    _seed(repo)
    seen: list[_Replays] = []

    def door(run):
        """Count only what the door itself reads, not the set-up before it."""
        seen.append(_Replays(repo, monkeypatch))
        return run()

    scenario(repo, door)

    (replays,) = seen
    assert replays.held == [], f"under the events lock: {replays.held}"
    assert replays.free >= 1, "nothing was read: the counter is not wired"


def _before_the_lock(monkeypatch, repo, write) -> None:
    """Another writer appends once, after the door's read and before it takes the lock."""
    real, done = EventLog.transaction, []

    def transaction(log, *args, **kw):
        if not done:
            done.append(1)
            write(EventLog(repo, "rival"))
        return real(log, *args, **kw)

    monkeypatch.setattr(EventLog, "transaction", transaction)


def test_a_batch_formed_between_the_read_and_the_lock_is_seen(repo, monkeypatch):
    _seed(repo)
    members = [{"item": "T1", "tip": "a" * 40, "paths": []}]
    other = [{"item": "T2", "tip": "b" * 40, "paths": []}]
    _before_the_lock(
        monkeypatch,
        repo,
        lambda log: BG.form(log, "b1", other, trigger="count", base_sha="0" * 40),
    )

    with pytest.raises(ValueError, match="already exists"):
        BG.form(_log(repo), "b1", members, trigger="count", base_sha="0" * 40)


def test_a_fact_remembered_since_the_offer_is_not_recorded_again(repo, monkeypatch):
    """`onboard memory --apply` judges the log under the lock, not the read its offer used."""
    _seed(repo)
    fact = Found("memory", "build-host", "build host", "notes.md", body="the host is shared")
    scan = HARNESS.HarnessScan(found=[fact])

    def offered(repo_, **kw):
        _log(repo).append("memory.recorded", "other-id", {"text": fact.body})
        return scan, [fact], []

    monkeypatch.setattr(HARNESS, "propose", offered)

    out = _ok(ONBOARD.memory(repo, apply=True, agent="a"))

    assert list(_state(repo).memories) == ["other-id"], out.data["actions"]
