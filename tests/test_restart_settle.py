"""RS-maintenance-window (the restart half): a recorded host restart is an EVENT, and the lanes
that died with it end as `transient`, so they resume under the same identity.

The falsifier: before this, the boot-id restart record was a machine-local file only, and a lane
killed by a reboot stayed `running` in the registry with its lease held until the lease expired
('stopped (reason unknown)'). The restart record and the registry are written by hand; no
process is started and nothing reads the real /proc.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli

from ddflow.api import healthwatch as HA
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import restart_settle as RS
from ddflow.services.lanes import registry as REG

BOOT = 5000.0


def _write_restart(repo: Path, previous="aaaaaaaa-1", cur="bbbbbbbb-2", boot=BOOT) -> None:
    p = repo / ".ddflow" / "local" / "restart.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {"previous": previous, "boot_id": cur, "detected_at": boot + 60, "boot_time": boot}
        )
    )


def _lane(repo: Path, lane: str, item: str, *, started: float, state=REG.RUNNING) -> None:
    REG.write(
        REG.Entry(
            lane=lane,
            repo=str(repo),
            item=item,
            holder=lane,
            state=state,
            started_at=started,
            supervisor_pid=999999,
            worktree=str(repo),
        )
    )


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    for i in ("X-1", "X-2", "X-3"):
        run_cli(repo, "task", "add", i, "--title", i, "--globs", f"src/{i}/*.py")
    for lane, item in (("lane-a", "X-1"), ("lane-b", "X-2")):
        code, out, err = run_cli(repo, "claim", item, "--no-worktree", agent=lane)
        assert code == 0, out + err
    return repo


def _events(repo: Path, kind: str) -> list[dict]:
    out = []
    for f in (repo / ".ddflow" / "events").glob("*.jsonl"):
        for ln in f.read_text().splitlines():
            e = json.loads(ln)
            if e["kind"] == kind:
                out.append(e)
    return out


def _settle(repo: Path, now: float = BOOT + 120):
    return RS.settle(repo, EventLog(repo, "ddflow"), Config.load(repo), now=now)


def test_no_restart_record_settles_nothing(proj):
    _lane(proj, "lane-a", "X-1", started=BOOT - 100)
    assert _settle(proj) == []
    assert not _events(proj, "host.restarted") and not _events(proj, "lane.ended")


def test_the_restart_is_recorded_as_one_event_per_boot(proj):
    _write_restart(proj)
    _settle(proj)
    _settle(proj)  # a second pass writes nothing new
    (e,) = _events(proj, "host.restarted")
    assert e["data"]["previous"] == "aaaaaaaa-1" and e["data"]["boot_id"] == "bbbbbbbb-2"
    assert e["data"]["boot_time"] == BOOT
    _write_restart(proj, previous="bbbbbbbb-2", cur="cccccccc-3", boot=BOOT + 9000)
    _settle(proj, now=BOOT + 9100)
    assert len(_events(proj, "host.restarted")) == 2  # the next boot is its own event


def test_a_lane_that_died_with_the_boot_ends_transient_and_its_lease_is_released(proj):
    _lane(proj, "lane-a", "X-1", started=BOOT - 100)
    _write_restart(proj)
    got = _settle(proj)
    assert [r["lane"] for r in got] == ["lane-a"]
    (end,) = _events(proj, "lane.ended")
    assert end["subject"] == "X-1" and end["data"]["class"] == "transient"
    assert end["data"]["lane"] == "lane-a" and "restarted" in end["data"]["detail"]
    released = [e for e in _events(proj, "lease.released") if e["subject"] == "X-1"]
    assert released, "the lease is released: the item is ready again"
    assert REG.read(proj, "lane-a").state == REG.ENDED
    assert "transient" in REG.read(proj, "lane-a").detail


def test_a_lane_started_after_the_boot_is_left_alone(proj):
    _lane(proj, "lane-a", "X-1", started=BOOT + 30)  # it began after the machine came up
    _write_restart(proj)
    assert _settle(proj) == []
    assert REG.read(proj, "lane-a").state == REG.RUNNING and not _events(proj, "lane.ended")


def test_an_ended_lane_is_not_ended_twice(proj):
    _lane(proj, "lane-a", "X-1", started=BOOT - 100, state=REG.ENDED)
    _write_restart(proj)
    assert _settle(proj) == [] and not _events(proj, "lane.ended")


def test_every_lane_of_the_boot_is_settled_once(proj):
    _lane(proj, "lane-a", "X-1", started=BOOT - 100)
    _lane(proj, "lane-b", "X-2", started=BOOT - 50)
    _write_restart(proj)
    assert sorted(r["lane"] for r in _settle(proj)) == ["lane-a", "lane-b"]
    assert _settle(proj) == []  # idempotent
    assert len(_events(proj, "lane.ended")) == 2


def test_the_knob_off_records_nothing(proj):
    (proj / ".ddflow" / "config.toml").write_text("[restart]\nsettle_lanes = false\n")
    _lane(proj, "lane-a", "X-1", started=BOOT - 100)
    _write_restart(proj)
    assert _settle(proj) == [] and not _events(proj, "host.restarted")


def test_the_health_pass_settles_the_lanes_and_says_so(proj):
    _lane(proj, "lane-a", "X-1", started=BOOT - 100)
    _write_restart(proj)
    out = HA.health(proj, run=True, agent="ddflow", now=BOOT + 120)
    assert [r["lane"] for r in out.data["settled"]] == ["lane-a"]
    assert [e["data"]["class"] for e in _events(proj, "lane.ended")] == ["transient"]


def test_a_read_only_health_look_changes_nothing(proj):
    _lane(proj, "lane-a", "X-1", started=BOOT - 100)
    _write_restart(proj)
    HA.health(proj, run=False, agent="ddflow", now=BOOT + 120)
    assert not _events(proj, "host.restarted") and not _events(proj, "lane.ended")
