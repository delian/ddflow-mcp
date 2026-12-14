"""The automatic pass recovers only its own dead lanes by default (AR-owner-scope).

A lapsed, clean lease is expired by the pass only when the lane's recorded owner is provably
dead and, under ``[recover].owners = "own"``, was the same coding agent on this clone. Anything
else is only proposed. Every repository here is pytest's disposable fixture.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.api import reporting as RP
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra import procowner as PO
from ddflow.infra.log import EventLog
from ddflow.services import leases as L
from ddflow.services import recovery as SR
from ddflow.services import recovery_trigger as RTR
from ddflow.services.lanes import owner as OW
from ddflow.services.lanes import owner_scope as OS

LANE = "crashed"


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _set(cfg: Path, section: str, lines: dict) -> None:
    text = cfg.read_text()
    body = "".join(f"{k} = {v}\n" for k, v in lines.items())
    for k in lines:
        text = re.sub(rf"(?m)^{k} = .*\n", "", text)
    if f"\n[{section}]\n" in text:
        text = text.replace(f"\n[{section}]\n", f"\n[{section}]\n{body}", 1)
    else:
        text += f"\n[{section}]\n{body}"
    cfg.write_text(text)


def _lapsed(repo: Path, *, dirty: bool = False, **recover) -> EventLog:
    """T1 claimed by ``LANE``, whose 1 s lease has lapsed, with no owner record yet."""
    run_cli(repo, "init")
    cfg = repo / ".ddflow" / "config.toml"
    _set(cfg, "lease", {"ttl_s": 1, "grace_s": 0})
    _set(cfg, "lane_owner", {"record_on_claim": "false"})
    if recover:
        _set(cfg, "recover", recover)
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "T1", {"parent": "P1", "title": "t", "globs": ["src/*"]})
    out = LC.claim(repo, "T1", agent=LANE)
    assert out.exit == 0, out.reason
    if dirty:
        (Path(out.data["worktree"]) / "work.py").write_text("x = 1\n")
    time.sleep(2.2)
    return log


def _own_record(log: EventLog, **over) -> None:
    """Append the lane's owner record: a dead claude process of this clone unless said."""
    data = {
        "lane": LANE,
        "epoch": 1,
        "via": "claim",
        "session": "s-old",
        "boot_id": PO.boot_id(),
        "pidns": PO.pid_namespace(),
        "host": PO.hostname(),
        "pid": _dead_pid(),
        "start": "1",
        "prev_epoch": 0,
        "prev_session": "",
        "harness": "claude",
        "clone": log.clone_id(),
    }
    data.update(over)
    log.append(OW.KIND, LANE, data)


def _expired(log: EventLog) -> bool:
    return bool(fold(log.read_all(), strict=False).items["T1"].lease.expired_at)


def _pass(repo: Path, harness: str = "claude") -> dict:
    return RTR.run_pass(repo, agent="op", harness=harness)


def test_a_dead_lane_of_another_harness_is_only_proposed_under_own(repo):
    log = _lapsed(repo)
    _own_record(log, harness="codex")
    report = _pass(repo)
    assert not _expired(log)
    assert report["applied"] == []
    assert [p["item"] for p in report["proposed"]] == ["T1"]
    assert "codex" in report["proposed"][0]["why"]


def test_its_own_dead_lane_is_expired(repo):
    log = _lapsed(repo)
    _own_record(log)
    report = _pass(repo)
    assert _expired(log), report
    assert report["planned"] == ["expire:T1"]
    assert report["proposed"] == []


def test_any_also_takes_another_harness(repo):
    log = _lapsed(repo, owners='"any"')
    _own_record(log, harness="codex")
    _pass(repo)
    assert _expired(log)


def test_an_unknown_value_means_own(repo):
    log = _lapsed(repo, owners='"all"')
    _own_record(log, harness="codex")
    report = _pass(repo)
    assert not _expired(log)
    assert [p["item"] for p in report["proposed"]] == ["T1"]


def test_a_pass_under_no_known_harness_takes_nothing_under_own(repo):
    log = _lapsed(repo)
    _own_record(log)
    report = _pass(repo, harness="")
    assert not _expired(log)
    assert [p["item"] for p in report["proposed"]] == ["T1"]


def test_the_report_counts_the_proposals_it_cuts(repo):
    log = _lapsed(repo, trigger_max_actions=1)
    log.append("task.added", "T2", {"parent": "P1", "title": "u", "globs": ["doc/*"]})
    assert LC.claim(repo, "T2", agent="other", no_worktree=True).exit == 0
    time.sleep(2.2)
    report = _pass(repo)
    assert (len(report["proposed"]), report["proposed_more"]) == (1, 1), report


@pytest.mark.parametrize("owners", ["own", "any"])
@pytest.mark.parametrize(
    "record",
    [
        None,  # no owner on record at all
        {"harness": ""},
        {"host": "another-host"},
        {"pidns": "pid:[1]"},
        {"launch_parent": True},
        "alive",
    ],
    ids=["unowned", "no-harness", "other-host", "other-pidns", "launch-parent", "live-peer"],
)
def test_never_taken(repo, owners, record):
    log = _lapsed(repo, owners=f'"{owners}"')
    if record == "alive":
        me = PO.probe()
        _own_record(log, pid=me.pid, start=me.start)
    elif record is not None:
        _own_record(log, **record)
    report = _pass(repo)
    assert not _expired(log), report
    assert [p["item"] for p in report["proposed"]] == ["T1"]


def test_own_means_this_clone(repo):
    log = _lapsed(repo)
    _own_record(log, clone="another-clone")
    _pass(repo)
    assert not _expired(log)


def test_a_record_older_than_the_claim_names_a_past_owner(repo):
    log = _lapsed(repo)
    _own_record(log)
    st = fold(log.read_all(), strict=False)
    lease = st.items["T1"].lease
    lease.acquired_at = time.time() + 60
    me = OS.me(log, harness="claude")
    rec = OW.latest(log.read_all())[LANE]
    assert "older" in OS.refusal(rec, lease, Config.load(repo), me)


def test_a_dirty_tree_is_never_expired(repo):
    log = _lapsed(repo, dirty=True)
    _own_record(log)
    report = _pass(repo)
    assert not _expired(log), report


def test_an_adoption_between_plan_and_apply_stops_the_expiry(repo):
    log = _lapsed(repo)
    _own_record(log)
    cfg = Config.load(repo)
    st = fold(log.read_all(), strict=False)
    actions, _ = RTR.plan(repo, cfg, st, log=log, harness="claude")
    assert [a.evidence["effect"] for a in actions] == ["expire"]
    _own_record(log, epoch=2, via="adopt", session="s-new", pid=PO.probe().pid)
    rows = SR.apply(repo, log, "op", actions, cfg=cfg)
    assert not _expired(log)
    assert not rows[0]["applied"] and "owner" in rows[0]["note"]


def test_the_cap_still_holds_for_expiry(repo):
    log = _lapsed(repo, max_attempts=0)
    _own_record(log)
    _pass(repo)
    assert not _expired(log)


def test_start_spawns_for_a_lapsed_lease_and_names_its_harness(repo, monkeypatch):
    log = _lapsed(repo)
    _own_record(log)
    started = []
    monkeypatch.setattr(RTR, "spawn", lambda *a, **k: started.append(a) or True)
    monkeypatch.setattr(RTR, "current_harness", lambda cfg: "claude")
    st = fold(log.read_all(), strict=False)
    assert RTR.start(repo, st=st, cfg=Config.load(repo), agent="op") is True
    assert started[0][1:] == ("op", "claude")


def test_the_detached_pass_takes_the_harness_as_an_argument(repo, capsys):
    log = _lapsed(repo)
    _own_record(log)
    assert RTR.main([str(repo), "op", "claude"]) == 0
    assert _expired(log)


def test_a_claim_records_its_harness_and_clone(repo, monkeypatch):
    run_cli(repo, "init")
    log = EventLog(repo, "lane-x")
    monkeypatch.setattr(OS, "harness_of", lambda here, environ: "gemini")
    me = PO.Instance("s", PO.boot_id(), PO.pid_namespace(), PO.hostname(), _dead_pid(), "1")
    OW.record_claim(log, Config(), "lane-x", me)
    rec = OW.latest(log.read_all())["lane-x"]
    assert (rec.harness, rec.clone) == ("gemini", log.clone_id(create=False))
    assert rec.clone


@pytest.mark.parametrize(
    ("environ", "expected"),
    [({"CLAUDE_CODE_SESSION_ID": "x"}, "claude"), ({}, "")],
)
def test_the_harness_of_an_owner_without_a_process_name(environ, expected):
    gone = PO.Instance("s", "b", "n", "h", _dead_pid(), "1")
    assert OS.harness_of(gone, environ) == expected
    assert OS.harness_of(None, environ) == ""


def test_a_claim_renewed_after_the_pass_folded_the_log_is_not_expired(repo):
    log = _lapsed(repo)
    _own_record(log)
    cfg = Config.load(repo)
    st = fold(log.read_all(), strict=False)
    assert L.renew(EventLog(repo, LANE), "T1")
    actions, _ = RTR.plan(repo, cfg, st, log=log, harness="claude")
    rows = SR.apply(repo, log, "op", actions, cfg=cfg)
    assert not _expired(log)
    assert all(not r["applied"] for r in rows), rows


def test_a_proposed_lease_keeps_its_resume_route_and_is_retried_only_each_interval(
    repo, monkeypatch
):
    log = _lapsed(repo)  # no owner record: only proposed
    started = []
    monkeypatch.setattr(RTR, "spawn", lambda *a, **k: started.append(a) or True)
    st = fold(log.read_all(), strict=False)
    cfg = Config.load(repo)
    assert RTR.start(repo, st=st, cfg=cfg, agent="op") is True
    assert RTR.start(repo, st=st, cfg=cfg, agent="op") is False
    assert _pass(repo)["applied"] == []
    assert "`ddflow recover`" in LC.brief(repo, agent="op").data["brief"]
    plan = RP.recover(repo, plan=True, agent="op").data["found"]
    assert [(a["item"], bool(a["command"])) for a in plan] == [("T1", True)]


@pytest.mark.parametrize("owners", ["own", "any"])
def test_an_owner_process_that_cannot_be_read_is_not_proven_dead(repo, monkeypatch, owners):
    log = _lapsed(repo, owners=f'"{owners}"')
    me = PO.probe()
    _own_record(log, pid=me.pid, start=me.start)
    real = PO.proc_start
    # hidepid: the process is there, its /proc entry is refused
    monkeypatch.setattr(PO, "proc_start", lambda pid: "" if pid == me.pid else real(pid))
    report = _pass(repo)
    assert not _expired(log), report
    assert "not proven dead" in report["proposed"][0]["why"]
