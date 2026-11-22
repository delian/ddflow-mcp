"""RS-owner-epoch: a named control-agent owner on every lane, an owners view (mine, peers,
orphans) and an `adopt` verb that is a compare-and-swap on the owner with fencing, so a restarted
control session can take over the lanes a dead one left, two of them never both take one, and the
old owner's later writes are refused."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from _cli_helpers import run_cli

from ddflow.config import Config
from ddflow.infra import procowner as PO
from ddflow.infra.log import EventLog
from ddflow.services.lanes import owner as OW

LANE = "lane-x"


@pytest.fixture
def log(repo: Path) -> EventLog:
    return EventLog(repo, "ctl")


@pytest.fixture
def cfg() -> Config:
    return Config()


def _cur(sessions_dir: str, env: dict) -> PO.Instance | None:
    """`procowner.current` with the variable names a Claude Code descriptor declares."""
    return PO.current([sessions_dir], ["CLAUDE_PID"], ["CLAUDE_CODE_SESSION_ID"], environ=env)


def _me() -> PO.Instance:
    """This very test process, as a control session that is alive."""
    pid = os.getpid()
    return PO.Instance(
        session="s-me",
        boot_id=PO.boot_id(),
        pidns=PO.pid_namespace(),
        host=PO.hostname(),
        pid=pid,
        start=PO.proc_start(pid),
    )


@pytest.fixture
def sleeper():
    """A second live process: another control session that is alive."""
    procs: list[subprocess.Popen] = []

    def make(session: str) -> PO.Instance:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        procs.append(p)
        return replace(_me(), session=session, pid=p.pid, start=PO.proc_start(p.pid))

    yield make
    for p in procs:
        p.kill()
        p.wait()


_EXITED: list[subprocess.Popen] = []


@pytest.fixture(autouse=True)
def _reap_the_exited():
    yield
    for p in _EXITED:
        p.wait()
    _EXITED.clear()


def _dead(session: str = "s-dead") -> PO.Instance:
    """A control session whose process has exited. Left unreaped (a zombie) until the test
    ends, so its pid cannot be handed to another process meanwhile."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    _EXITED.append(p)
    start = PO.proc_start(p.pid)
    os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)  # blocks until it exited, does not reap
    return replace(_me(), session=session, pid=p.pid, start=start or "1")


def _rows(log, cfg, here, now=None):
    return OW.view(log.read_all(), None, cfg, now or time.time(), here)


def _by_lane(view) -> dict:
    return {r["lane"]: r for r in view["rows"]}


def test_a_claim_records_the_owner_at_epoch_one_and_is_idempotent(log, cfg):
    me = _me()
    first = OW.record_claim(log, cfg, LANE, me)
    assert first is not None and (first.epoch, first.via, first.session) == (1, "claim", "s-me")
    assert OW.record_claim(log, cfg, LANE, me) is None  # same instance: no second event
    kinds = [e.kind for e in log.read_all()]
    assert kinds.count("lane.owned") == 1


def test_a_new_instance_claiming_the_lane_takes_the_next_epoch(log, cfg):
    OW.record_claim(log, cfg, LANE, _dead())
    again = OW.record_claim(log, cfg, LANE, _me())
    assert again is not None and again.epoch == 2 and again.prev_session == "s-dead"


def test_the_view_tells_mine_from_peers_from_orphans(log, cfg, sleeper):
    me, peer = _me(), sleeper("s-peer")
    OW.record_claim(log, cfg, "mine-lane", me)
    OW.record_claim(log, cfg, "peer-lane", peer)
    OW.record_claim(log, cfg, "orphan-lane", _dead())
    rows = _by_lane(_rows(log, cfg, me))
    assert rows["mine-lane"]["class"] == "mine"
    assert rows["peer-lane"]["class"] == "peer"
    orphan = rows["orphan-lane"]
    assert orphan["class"] == "orphan" and orphan["decided"] is True
    assert "exited" in orphan["why"]
    # orphans first: they are what a new control session came to find
    assert _rows(log, cfg, me)["rows"][0]["class"] == "orphan"


def test_a_changed_boot_id_decides_an_owner_dead_without_waiting_for_a_heartbeat(log, cfg):
    gone = replace(_me(), session="s-old", boot_id="boot-before-the-restart")
    OW.record_claim(log, cfg, LANE, gone)
    row = _by_lane(_rows(log, cfg, _me()))[LANE]
    assert row["class"] == "orphan" and row["decided"] is True and "reboot" in row["why"]


def test_an_owner_on_another_host_is_undecided_until_its_heartbeat_is_stale(log, cfg):
    far = replace(_me(), session="s-far", host="some-other-host", boot_id="elsewhere")
    ev = OW.record_claim(log, cfg, LANE, far)
    assert ev is not None
    fresh = _by_lane(_rows(log, cfg, _me(), now=ev.at + 10))[LANE]
    assert fresh["class"] == "peer" and fresh["decided"] is False
    late = _by_lane(_rows(log, cfg, _me(), now=ev.at + cfg.lane_owner.ttl_s + 1))[LANE]
    assert late["class"] == "orphan" and late["decided"] is False and "heartbeat" in late["why"]


def test_adopt_takes_an_orphan_and_bumps_the_epoch(log, cfg):
    OW.record_claim(log, cfg, LANE, _dead())
    got = OW.adopt(log, cfg, LANE, _me())
    assert got.ok, got.why
    assert (got.owned.epoch, got.owned.via, got.owned.prev_epoch) == (2, "adopt", 1)
    row = _by_lane(_rows(log, cfg, _me()))[LANE]
    assert row["class"] == "mine" and row["epoch"] == 2
    notes = [e for e in log.read_all() if e.kind == "session.note"]
    assert notes and LANE in notes[-1].data["text"] and "epoch 1 -> 2" in notes[-1].data["text"]


def test_a_live_owner_silent_past_the_ttl_is_taken_only_with_its_epoch_and_is_fenced(
    log, cfg, sleeper
):
    peer = sleeper("s-stalled")
    ev = OW.record_claim(log, cfg, LANE, peer)
    late = ev.at + cfg.lane_owner.ttl_s + 1
    fresh = OW.adopt(log, cfg, LANE, _me(), epoch=1, now=ev.at + 5)
    assert not fresh.ok and "alive" in fresh.why
    blind = OW.adopt(log, cfg, LANE, _me(), now=late)
    assert not blind.ok and "epoch=1" in blind.why  # it says how to take it, deliberately
    got = OW.adopt(log, cfg, LANE, _me(), epoch=1, now=late)
    assert got.ok and got.owned.epoch == 2
    assert "epoch 1" in OW.fenced(log.read_all(), cfg, LANE, peer)  # the paused owner is fenced


def test_adopt_of_an_unowned_lane_with_a_stale_epoch_loses_the_swap(log, cfg):
    got = OW.adopt(log, cfg, "never-owned", _me(), epoch=7)
    assert not got.ok and "no owner yet" in got.why
    assert OW.adopt(log, cfg, "never-owned", _me(), epoch=0).ok


def test_a_heartbeat_backfill_is_not_recorded_as_a_claim(log, cfg):
    got = OW.record_claim(log, cfg, LANE, _me(), first_only=True)
    assert got is not None and got.via == "heartbeat"


def test_adopt_refuses_a_live_owner(log, cfg, sleeper):
    OW.record_claim(log, cfg, LANE, sleeper("s-peer"))
    got = OW.adopt(log, cfg, LANE, _me())
    assert not got.ok and "alive" in got.why
    assert [e.kind for e in log.read_all()].count("lane.owned") == 1


def test_adopt_of_a_lane_nobody_owns_takes_it_only_when_its_lease_is_gone(log, cfg):
    got = OW.adopt(log, cfg, "never-owned", _me(), holds_live_lease=True)
    assert not got.ok and "live lease" in got.why
    got = OW.adopt(log, cfg, "never-owned", _me(), holds_live_lease=False)
    assert got.ok and got.owned.epoch == 1


def test_two_controllers_adopt_the_same_orphan_only_one_wins(log, cfg, sleeper):
    OW.record_claim(log, cfg, LANE, _dead())
    b, c = _me(), sleeper("s-c")
    first = OW.adopt(log, cfg, LANE, b, epoch=1)
    second = OW.adopt(log, cfg, LANE, c, epoch=1)  # both read epoch 1 from the same view
    assert first.ok and not second.ok
    assert "epoch is now 2" in second.why and "s-me" in second.why
    owned = [e for e in log.read_all() if e.kind == "lane.owned"]
    assert [e.data["epoch"] for e in owned] == [1, 2]  # the loser wrote nothing


def test_a_race_of_threads_on_one_orphan_has_exactly_one_winner(repo, cfg, sleeper):
    OW.record_claim(EventLog(repo, "ctl"), cfg, LANE, _dead())
    candidates = [_me()] + [sleeper(f"s-{i}") for i in range(5)]
    results: list = []

    def go(here):
        results.append(OW.adopt(EventLog(repo, "ctl"), cfg, LANE, here, epoch=1))

    threads = [threading.Thread(target=go, args=(c,)) for c in candidates]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for r in results if r.ok) == 1
    owned = [e for e in EventLog(repo, "ctl").read_all() if e.kind == "lane.owned"]
    assert [e.data["epoch"] for e in owned] == [1, 2]


def test_a_stale_owner_is_fenced_after_the_adoption(log, cfg, sleeper):
    old = replace(_me(), session="s-old", boot_id="boot-before-the-restart")
    OW.record_claim(log, cfg, LANE, old)
    assert OW.fenced(log.read_all(), cfg, LANE, old) == ""  # still the owner: it may write
    assert OW.adopt(log, cfg, LANE, _me()).ok
    why = OW.fenced(log.read_all(), cfg, LANE, old)
    assert "epoch 1" in why and "epoch 2" in why and "s-me" in why
    assert OW.fenced(log.read_all(), cfg, LANE, _me()) == ""  # the new owner writes
    assert OW.fenced(log.read_all(), cfg, LANE, sleeper("s-stranger")) == ""  # never an owner


def test_when_two_clones_both_adopted_the_loser_is_fenced_once_the_logs_merge(log, cfg, sleeper):
    OW.record_claim(log, cfg, LANE, _dead())
    a, b = _me(), sleeper("s-b")
    # both wrote epoch 2 without seeing each other (two clones), then the logs merged
    for who in (a, b):
        log.append(OW.KIND, LANE, OW._data(LANE, who, 2, "adopt", None))
    events = log.read_all()
    winner = OW.latest(events)[LANE].session
    loser = b if winner == a.session else a
    assert OW.fenced(events, cfg, LANE, loser) != ""
    assert OW.fenced(events, cfg, LANE, a if loser is b else b) == ""


def test_proc_start_of_garbage_is_empty_not_an_error():
    assert PO.proc_start("garbage") == "" and PO.proc_start(None) == ""  # type: ignore[arg-type]


def test_the_same_session_resumed_is_not_fenced_by_its_own_older_record(log, cfg):
    old = replace(_me(), session="s-me", boot_id="boot-before-the-restart")
    OW.record_claim(log, cfg, LANE, old)
    assert OW.adopt(log, cfg, LANE, _me()).ok  # the resumed session adopts its own lane
    assert OW.fenced(log.read_all(), cfg, LANE, old) == ""


def test_a_heartbeat_gives_an_unowned_lane_its_first_owner_and_never_takes_an_owned_one(
    log, cfg, monkeypatch, tmp_path
):
    monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-hb")
    cfg.lane_owner.sessions_dir = str(tmp_path / "none")
    assert OW.heartbeat_check(log, cfg, log.read_all(), LANE) == ""
    owned = OW.latest(log.read_all())[LANE]
    assert (owned.epoch, owned.session) == (1, "s-hb")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-other")
    assert OW.heartbeat_check(log, cfg, log.read_all(), LANE) == ""  # not stale: never an owner
    assert OW.latest(log.read_all())[LANE].session == "s-hb"  # and not taken over


def test_fencing_can_be_turned_off(log, cfg):
    old = replace(_me(), session="s-old", boot_id="boot-before-the-restart")
    OW.record_claim(log, cfg, LANE, old)
    OW.adopt(log, cfg, LANE, _me())
    cfg.lane_owner.fence = "off"
    assert OW.fenced(log.read_all(), cfg, LANE, old) == ""


def test_the_view_is_bounded_and_says_how_many_it_cut(log, cfg):
    me = _me()
    for i in range(7):
        OW.record_claim(log, cfg, f"lane-{i}", me)
    cfg.lanes.fleet_max_rows = 3
    view = _rows(log, cfg, me)
    assert len(view["rows"]) == 3 and view["more"] == 4
    assert len(OW.view(log.read_all(), None, cfg, time.time(), me, show_all=True)["rows"]) == 7


def test_an_instance_is_read_from_the_harness_session_file(tmp_path, monkeypatch):
    pid = os.getpid()
    (tmp_path / f"{pid}.json").write_text(
        json.dumps({"pid": pid, "sessionId": "sess-1", "procStart": PO.proc_start(pid)})
    )
    here = _cur(str(tmp_path), {})
    assert here is not None and (here.session, here.pid) == ("sess-1", pid)
    assert here.start == PO.proc_start(pid) and here.boot_id == PO.boot_id()
    # a session file whose start time does not match the live process is a reused pid: ignored
    (tmp_path / f"{pid}.json").write_text(
        json.dumps({"pid": pid, "sessionId": "sess-1", "procStart": "1"})
    )
    assert _cur(str(tmp_path), {}) is None


def test_an_instance_falls_back_to_the_environment_the_harness_exports(tmp_path):
    pid = os.getpid()
    env = {"CLAUDE_PID": str(pid), "CLAUDE_CODE_SESSION_ID": "sess-env"}
    here = _cur(str(tmp_path / "none"), env)
    assert here is not None and (here.session, here.pid) == ("sess-env", pid)
    assert _cur(str(tmp_path / "none"), {}) is None


def test_an_inherited_pid_variable_is_not_believed_without_proof(tmp_path, sleeper):
    other = sleeper("s-x")  # alive, but not an ancestor of this process and no session file
    env = {"CLAUDE_PID": str(other.pid), "CLAUDE_CODE_SESSION_ID": "s-x"}
    assert _cur(str(tmp_path / "none"), env) is None
    # the harness's session file for that pid proves it
    (tmp_path / f"{other.pid}.json").write_text(
        json.dumps({"sessionId": "s-x", "procStart": other.start})
    )
    assert _cur(str(tmp_path), env).session == "s-x"
    (tmp_path / f"{other.pid}.json").write_text(
        json.dumps({"sessionId": "s-other", "procStart": other.start})
    )
    assert _cur(str(tmp_path), env) is None  # it names another session


def test_a_namespace_of_another_pid_space_is_never_called_dead_by_its_boot_id():
    rec = replace(_me(), pidns="pid:[4026539999]", boot_id="another-boot", pid=1)
    assert PO.verdict(rec, _me())[0] == "unknown"


# --- through the commands -------------------------------------------------------------


def _controller(monkeypatch, tmp_path, session: str, pid: int) -> None:
    """Run the next commands under control session ``session`` in the process ``pid``: the
    session file the harness keeps for it, and the variables it exports."""
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / f"{pid}.json").write_text(
        json.dumps({"sessionId": session, "procStart": PO.proc_start(pid)})
    )
    monkeypatch.setenv("DDFLOW_LANE_OWNER_RECORD_ON_CLAIM", "true")
    monkeypatch.setenv("CLAUDE_PID", str(pid))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
    monkeypatch.setenv("DDFLOW_LANE_OWNER_SESSIONS_DIR", str(sessions))


def _json(repo, *argv, agent=""):
    code, out, err = run_cli(repo, "--json", *argv, agent=agent)
    return code, (json.loads(out) if out.strip().startswith(("{", "[")) else out), err


def test_claim_records_the_owner_and_lanes_owners_lists_it(repo, monkeypatch, tmp_path):
    _controller(monkeypatch, tmp_path, "s-ctl", os.getpid())
    run_cli(repo, "init")
    assert run_cli(repo, "task", "add", "U", "--title", "u", "--globs", "u.py")[0] == 0
    code, out, err = run_cli(repo, "claim", "U", agent=LANE)
    assert code == 0, out + err
    code, data, err = _json(repo, "lanes", "owners")
    assert code == 0, err
    row = next(r for r in data["owners"]["rows"] if r["lane"] == LANE)
    assert (row["class"], row["epoch"], row["session"]) == ("mine", 1, "s-ctl")
    text = run_cli(repo, "lanes", "owners")[1]
    assert LANE in text and "mine" in text


def test_the_adopt_command_takes_an_orphan_and_fences_the_old_owner(
    repo, monkeypatch, tmp_path, sleeper
):
    run_cli(repo, "init")
    assert run_cli(repo, "task", "add", "U", "--title", "u", "--globs", "u.py")[0] == 0
    old = sleeper("s-old")
    _controller(monkeypatch, tmp_path, "s-old", old.pid)
    assert run_cli(repo, "claim", "U", agent=LANE)[0] == 0
    # the old control session's process goes away, as in a restart
    os.kill(old.pid, 9)
    time.sleep(0.3)
    _controller(monkeypatch, tmp_path, "s-new", os.getpid())
    code, data, err = _json(repo, "lanes", "adopt", LANE, "--epoch", "1")
    assert code == 0, json.dumps(data)[:3000]
    assert data["owner"]["epoch"] == 2 and data["owner"]["session"] == "s-new"
    # a second controller that read the same epoch loses the compare-and-swap
    code, data, err = _json(repo, "lanes", "adopt", LANE, "--epoch", "1")
    assert code == 3 and "epoch is now 2" in json.dumps(data), (code, data)
    # the old owner wakes up (its session id comes back from a resumed process): fenced
    (tmp_path / "sessions" / f"{os.getpid()}.json").unlink()  # the test is not the old owner
    woken = sleeper("s-old")  # the same session in a process that is alive again
    _controller(monkeypatch, tmp_path, "s-old", woken.pid)
    code, out, err = run_cli(repo, "heartbeat", "U", agent=LANE)
    assert code == 3 and "epoch 2" in out + err, (code, out, err)
    code, out, err = run_cli(repo, "claim", "U", agent=LANE)
    assert code == 3 and "epoch 2" in out + err, (code, out, err)
    # the adopter heartbeats fine
    _controller(monkeypatch, tmp_path, "s-new", os.getpid())
    assert run_cli(repo, "heartbeat", "U", agent=LANE)[0] == 0


def test_adopt_needs_a_lane_name(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "lanes", "adopt")
    assert code == 1 and "lane" in (out + err)


def test_the_view_has_a_shortlist_a_session_start_can_read(log, cfg):
    """RS-session-start-resume reads `orphans()`: a short list of (lane, epoch, why)."""
    OW.record_claim(log, cfg, LANE, _dead())
    OW.record_claim(log, cfg, "mine-lane", _me())
    found = OW.orphans(log.read_all(), None, cfg, time.time(), _me())
    assert [(o["lane"], o["epoch"]) for o in found] == [(LANE, 1)]
