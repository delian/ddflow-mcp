"""The last check-then-act doors never replay the log while the events lock is held
(fix-Block-replay-remaining-doors, after its slices): phase close, bug reopen, lazy file
acquisition, the recovery attempt records and the recovery effects themselves.

Each runs while a writer appends during every read made without the lock, so a
`decide_then_append` takes its last try, under the lock: that may apply what was appended,
never read or fold the whole log again.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

import pytest
from conftest import run_cli
from test_log_catchup_doors import _Replays, _seed

from ddflow.api import bug_reopen as REOPEN
from ddflow.api import lifecycle as LC
from ddflow.api.reporting import recovery as REPORTING
from ddflow.config import Config
from ddflow.core.recovery_plan import Action
from ddflow.infra.log import EventLog
from ddflow.services import leases as L
from ddflow.services import logview as LV
from ddflow.services import phase_close as PC
from ddflow.services import recovery as REC
from ddflow.services.leases import common as LCOMMON


def _log(repo: Path) -> EventLog:
    return EventLog(repo, "a")


def _phase_close(repo):
    return lambda: not PC.close(_log(repo), "P1", imported=True).ok


def _bug_reopen(repo):
    log = _log(repo)
    log.append("bug.found", "B1", {"summary": "something"})
    log.append("bug.invalid", "B1", {"reason": "no", "evidence": "`pytest -q`"})
    return lambda: REOPEN.bug_reopen(repo, "B1", reason="it was real", agent="a").exit == 0


def _acquire_files(repo):
    def run():
        with pytest.raises(L.LeaseError, match="declared lease"):
            L.acquire_files(_log(repo), Config.load(repo), "T1", "a", ["s/T1/x.py"])
        return True

    return run


def _record_resume(repo):
    return lambda: LCOMMON.record_resume(_log(repo), "T1", "lease-e1")


def _record_expiry(repo):
    _log(repo).append("lease.expired", "T1", {"holder": "a", "event": "lease-e1"})
    return lambda: LCOMMON.record_expiry_attempt(_log(repo), "T1", "lease-e1", fresh_expiry=True)


def _action(effect: str) -> Action:
    return Action("T1", "safe_auto", "c", "r", evidence={"effect": effect})


def _expire_decision(repo):
    def run():
        row = REC._expire(repo, _log(repo), _action("expire"), Config.load(repo))
        return "no complete claim/tree fence" in row["note"]

    return run


def _abandon_decision(repo):
    def run():
        act = _action("abandon_stale_backlog")
        row = REC._abandon_stale_backlog(repo, _log(repo), "a", act, Config.load(repo))
        print(row)
        return "no complete claim/tree fence" in row["note"]

    return run


DOORS = [
    _phase_close,
    _bug_reopen,
    _acquire_files,
    _record_resume,
    _record_expiry,
    _expire_decision,
    _abandon_decision,
]


@pytest.mark.parametrize("scenario", DOORS, ids=lambda f: f.__name__.strip("_"))
def test_door_never_replays_the_log_under_the_lock(repo, monkeypatch, scenario):
    _seed(repo)
    door = scenario(repo)
    replays = _Replays(repo, monkeypatch)
    assert door()
    assert replays.free, "the door read nothing outside the lock"
    assert replays.held == []


def test_recover_apply_never_replays_the_log_under_the_lock(repo, monkeypatch):
    """The whole expiry effect, not just its decision: the breaker evidence, the expiry, its
    attempt record and the deferred cleanup."""
    run_cli(repo, "init")
    cfg = repo / ".ddflow" / "config.toml"
    text = re.sub(r"(?m)^(ttl_s|grace_s) = .*\n", "", cfg.read_text())
    cfg.write_text(text.replace("[lease]\n", "[lease]\nttl_s = 1\ngrace_s = 0\n", 1))
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "T1", {"parent": "P1", "title": "t", "globs": ["src/*"]})
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "setup"], check=True)
    out = LC.claim(repo, "T1", agent="crashed")
    assert out.exit == 0, out.reason
    wt = Path(out.data["worktree"])
    (wt / "work.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(wt), "add", "work.py"], check=True)
    subprocess.run(["git", "-C", str(wt), "commit", "-qm", "the wanted work"], check=True)
    time.sleep(2.2)

    replays = _Replays(repo, monkeypatch)
    done = REPORTING.recover(repo, apply=True, agent="guard-test", owners="any")
    assert done.exit == 0, done.reason
    said = str(done.data)
    monkeypatch.undo()
    lease = _state_of(repo).items["T1"].lease
    assert lease is not None and lease.expired_at, said
    assert replays.free, "recover read nothing in this process"
    assert replays.held == []


def _state_of(repo: Path):
    from ddflow.core.model import fold

    return fold(EventLog(repo, "reader").read_all(), strict=False)


def test_stale_backlog_abandon_never_replays_the_log_under_the_lock(repo, monkeypatch):
    """The abandon effect works on the state its decision verified, under the lock."""
    run_cli(repo, "init")
    cfg = repo / ".ddflow" / "config.toml"
    text = re.sub(r"(?m)^(ttl_s|grace_s) = .*\n", "", cfg.read_text())
    cfg.write_text(text.replace("[lease]\n", "[lease]\nttl_s = 1\ngrace_s = 0\n", 1))
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    log.append("task.added", "T1", {"parent": "P1", "title": "t", "globs": ["src/*"]})
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "setup"], check=True)
    assert LC.claim(repo, "T1", agent="crashed").exit == 0
    LC.release(repo, "T1", note="test")
    log.append("task.added", "T2", {"parent": "P1", "title": "advance", "globs": ["x/*"]})
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "events-only"], check=True)

    code, out, err = run_cli(repo, "--json", "recover", "--all", "--plan")
    assert code == 0, err
    keys = ("item", "cls", "command", "reason", "attempts", "evidence")
    (action,) = [
        Action(**{k: r[k] for k in keys})
        for r in json.loads(out)
        if r.get("evidence", {}).get("effect") == "abandon_stale_backlog"
    ]

    replays = _Replays(repo, monkeypatch)
    rows = REC.apply(repo, _log(repo), "a", [action], Config.load(repo))
    monkeypatch.undo()
    assert _state_of(repo).items["T1"].state == "abandoned", rows
    assert replays.free, "recover read nothing outside the lock"
    assert replays.held == []


def test_a_resume_recorded_after_the_view_was_made_is_seen(repo):
    """The view is brought forward on every read, so an attempt another worker recorded since
    it was made still counts: the grace deadline is not slid."""
    _seed(repo)
    log = _log(repo)
    with LV.log_view():
        LV.view_state(log)
        assert LCOMMON.record_resume(EventLog(repo, "other"), "T1", "lease-e1")
        assert not LCOMMON.record_resume(log, "T1", "lease-e1")
