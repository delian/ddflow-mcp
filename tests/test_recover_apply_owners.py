"""`recover --apply` acts only on the caller's own lanes (HYB-recover-apply-own-only).

The explicit command follows the automatic pass's default (AR-owner-scope): a lane with no coding
agent on record, another agent's or a user-run session's is skipped and named; `--owners any`
or `[recover].owners = "any"` widens it. Every repository here is pytest's disposable fixture.
"""

from __future__ import annotations

import time
from pathlib import Path

from conftest import run_cli
from test_recovery_owner_scope import _dead_pid, _set  # noqa: F401  (shared fixtures)

from ddflow.api import lifecycle as LC
from ddflow.api import reporting as RP
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import recovery_scope as RS
from ddflow.services import recovery_trigger as RTR
from ddflow.services.lanes import owner as OW

LANE = "crashed"


def _lapsed(repo: Path, **recover) -> EventLog:
    run_cli(repo, "init")
    cfg = repo / ".ddflow" / "config.toml"
    _set(cfg, "lease", {"ttl_s": 1, "grace_s": 0})
    _set(cfg, "lane_owner", {"record_on_claim": "false"})
    if recover:
        _set(cfg, "recover", recover)
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "T1", {"parent": "P1", "title": "t", "globs": ["src/*"]})
    assert LC.claim(repo, "T1", agent=LANE).exit == 0
    time.sleep(2.2)
    return log


def _record(log: EventLog, **over) -> None:
    data = {
        "lane": LANE, "epoch": 1, "via": "claim", "session": "s-old", "boot_id": "b",
        "pidns": "p", "host": "h", "pid": 1, "start": "1", "prev_epoch": 0,
        "prev_session": "", "harness": "claude", "clone": log.clone_id(),
    }  # fmt: skip
    data.update(over)
    log.append(OW.KIND, LANE, data)


def _user_session(log: EventLog, lane: str = LANE) -> None:
    log.append(
        "controller.started", "ctl-user",
        {"lane": lane, "harness": "claude", "role": "user", "source": "harness", "ref": "r",
         "clone": log.clone_id()},
    )  # fmt: skip


def _expired(log: EventLog) -> bool:
    return bool(fold(log.read_all(), strict=False).items["T1"].lease.expired_at)


def _apply(repo: Path, monkeypatch, *, harness="claude", agent="op", **kw):
    monkeypatch.setattr(RTR, "current_harness", lambda cfg: harness)
    return RP.recover(repo, apply=True, agent=agent, **kw)


def test_another_agents_lane_is_skipped_and_named(repo, monkeypatch):
    log = _lapsed(repo)
    _record(log, harness="codex")
    out = _apply(repo, monkeypatch)
    assert not _expired(log)
    assert [r["item"] for r in out.data["skipped"]] == ["T1"]
    assert "codex" in out.data["skipped"][0]["note"]


def test_its_own_lane_is_expired(repo, monkeypatch):
    log = _lapsed(repo)
    _record(log)
    out = _apply(repo, monkeypatch)
    assert _expired(log), out.data
    assert out.data["skipped"] == []


def test_a_lane_with_no_agent_on_record_is_skipped(repo, monkeypatch):
    log = _lapsed(repo)
    out = _apply(repo, monkeypatch)
    assert not _expired(log)
    assert "no coding agent on record" in out.data["skipped"][0]["note"]
    _record(log, harness="")
    assert not _expired(log)
    assert _apply(repo, monkeypatch).data["skipped"]


def test_a_user_run_sessions_agent_is_skipped_even_of_the_same_harness(repo, monkeypatch):
    log = _lapsed(repo)
    _record(log)
    _user_session(log)
    out = _apply(repo, monkeypatch)
    assert not _expired(log)
    assert "user-run session" in out.data["skipped"][0]["note"]


def test_the_lane_name_alone_proves_nothing(repo, monkeypatch):
    log = _lapsed(repo)
    out = _apply(repo, monkeypatch, harness="", agent=LANE)
    assert not _expired(log) and out.data["skipped"]  # no record: no proof, even by name
    _record(log, harness="codex")
    out = _apply(repo, monkeypatch, harness="claude", agent=LANE)
    assert not _expired(log) and out.data["skipped"]  # another coding agent's record, same name


def test_the_per_call_option_widens(repo, monkeypatch):
    log = _lapsed(repo)
    _record(log, harness="codex")
    out = _apply(repo, monkeypatch, owners="any")
    assert _expired(log) and out.data["skipped"] == []


def test_the_knob_widens_and_the_option_narrows_again(repo, monkeypatch):
    log = _lapsed(repo, owners='"any"')
    _record(log, harness="codex")
    out = _apply(repo, monkeypatch, owners="own")
    assert not _expired(log) and out.data["skipped"]
    _apply(repo, monkeypatch)
    assert _expired(log)


def test_all_apply_follows_the_same_scope(repo, monkeypatch):
    log = _lapsed(repo)
    _record(log, harness="codex")
    out = _apply(repo, monkeypatch, all=True)
    assert not _expired(log)
    assert [r["item"] for r in out.data["skipped"]] == ["T1"]


def test_an_unknown_value_means_own():
    class Cfg:
        class recover:
            owners = "everyone"

    assert RS.mode(Cfg) == "own" and RS.mode(Cfg, "any") == "any"


def test_an_owner_record_older_than_the_claim_names_a_past_owner(repo, monkeypatch):
    import dataclasses

    log = _lapsed(repo)
    _record(log)
    real = OW.latest
    monkeypatch.setattr(
        OW,
        "latest",
        lambda events: {k: dataclasses.replace(v, at=1.0) for k, v in real(events).items()},
    )
    out = _apply(repo, monkeypatch)
    assert not _expired(log)
    assert "older than the claim" in out.data["skipped"][0]["note"]


def _partition(repo: Path, monkeypatch, actions, **kw):
    from ddflow.api import controllers as CA
    from ddflow.config import Config
    from ddflow.services import identity as ID

    cfg = Config.load(repo)
    log = ID.open_log(repo, cfg, "op")[0]
    st = fold(log.read_all(), strict=False)
    return RS.partition(
        actions, log=log, cfg=cfg, st=st, harness="claude", known=CA.standing(cfg, log)[0], **kw
    )


def test_every_lane_mutating_safe_effect_is_scoped_and_proposals_are_left_alone(repo, monkeypatch):
    from ddflow.core import recovery_plan as RP

    log = _lapsed(repo)
    _record(log, harness="codex")
    acts = [
        RP.Action("T1", RP.SAFE_AUTO, "c", "r", evidence={"effect": e, "holder": LANE})
        for e in ("abandon_stale_backlog", "repair_base_ref", "expire")
    ]
    acts.append(
        RP.Action("T1", RP.PROPOSE, "c", "r", evidence={"effect": "resume", "holder": LANE})
    )
    acts.append(RP.Action("J", RP.SAFE_AUTO, "c", "r", evidence={"effect": "job_end"}))
    kept, skipped = _partition(repo, monkeypatch, acts)
    assert [a.evidence["effect"] for a in kept] == ["resume", "job_end"]
    assert [s["effect"] for s in skipped] == ["abandon_stale_backlog", "repair_base_ref", "expire"]


def test_an_allowed_expiry_carries_its_owner_record_for_revalidation(repo, monkeypatch):
    from ddflow.core import recovery_plan as RP

    log = _lapsed(repo)
    _record(log)
    act = RP.Action("T1", RP.SAFE_AUTO, "c", "r", evidence={"effect": "expire", "holder": LANE})
    kept, skipped = _partition(repo, monkeypatch, [act])
    assert kept == [act] and skipped == []
    assert act.evidence["owner_record"]
