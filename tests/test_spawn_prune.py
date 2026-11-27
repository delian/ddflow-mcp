"""XA-spawn-prune: the spawned-lane files are bounded.

Each spawned lane leaves `.ddflow/local/lanes/<lane>.json`, `.log`, `.events.jsonl` (and its home
directory); a `{prompt_file}` plan leaves a brief under `.ddflow/local/spawn/briefs/`. Nothing removed
them. Now `spawn.keep_ended` bounds both: the oldest ENDED lanes' files go first, a live lane is never
touched, and `ddflow spawn status` with no lane lists the known lanes, newest first, bounded.
FALSIFIER: after more ended lanes than the knob keeps, every one is still on disk.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from conftest import run_cli

from ddflow.services import jobs as J
from ddflow.services.lanes import registry as REG


def _lane(
    repo: Path, name: str, *, state: str = "ended", ended: float = 0.0, live_pid: int = 0
) -> None:
    home = repo / REG.DIR / name
    home.mkdir(parents=True, exist_ok=True)
    (home / "session.txt").write_text("x")
    log = repo / REG.DIR / f"{name}.log"
    log.write_text("log")
    REG.write(
        REG.Entry(
            lane=name, repo=str(repo), item="X-1", state=state, ended_at=ended, started_at=ended - 1,
            home=str(home), log=str(log), supervisor_pid=live_pid,
            supervisor_start=J.proc_start(live_pid) if live_pid else "",
        )
    )  # fmt: skip
    REG.append_event(repo, name, {"seq": 1, "event": "started", "fields": {}}, max_bytes=10_000)


def _files(repo: Path, name: str) -> list[Path]:
    d = repo / REG.DIR
    return [d / f"{name}.json", d / f"{name}.log", d / f"{name}.events.jsonl", d / name]


def test_the_oldest_ended_lanes_go_first_and_a_live_one_stays(tmp_path: Path):
    repo = tmp_path
    for i in range(8):
        _lane(repo, f"old-{i}", ended=1000.0 + i)
    _lane(repo, "running", state="running", ended=0.0, live_pid=os.getpid())
    gone = REG.prune(repo, keep=3, now=time.time())
    assert sorted(gone) == [f"old-{i}" for i in range(5)]
    for i in range(5):
        assert not any(p.exists() for p in _files(repo, f"old-{i}"))
    for i in range(5, 8):
        assert all(p.exists() for p in _files(repo, f"old-{i}"))
    assert all(p.exists() for p in _files(repo, "running"))


def test_prune_sees_past_the_listing_cap(tmp_path: Path, monkeypatch):
    repo = tmp_path
    for i in range(6):
        _lane(repo, f"l-{i}", ended=10.0 + i)
    monkeypatch.setattr(REG, "MAX_ENTRIES", 2)
    assert len(REG.prune(repo, keep=1, now=time.time())) == 5


def test_keep_zero_removes_every_ended_lane(tmp_path: Path):
    _lane(tmp_path, "a", ended=1.0)
    assert REG.prune(tmp_path, keep=0, now=time.time()) == ["a"]


def test_plan_briefs_are_bounded_oldest_first(tmp_path: Path):
    from ddflow.api import spawn as api

    d = tmp_path / api.BRIEFS
    d.mkdir(parents=True)
    for i in range(6):
        f = d / f"w-{i}.md"
        f.write_text("b")
        os.utime(f, (1000 + i, 1000 + i))
    gone = api.prune_briefs(tmp_path, keep=2)
    assert sorted(p.name for p in d.iterdir()) == ["w-4.md", "w-5.md"] and len(gone) == 4


def test_status_without_a_lane_lists_lanes_newest_first(repo):
    run_cli(repo, "init")
    for i in range(3):
        _lane(repo, f"lane-{i}", ended=100.0 + i)
    code, out, err = run_cli(repo, "--json", "spawn", "status")
    assert code == 0, err
    lanes = json.loads(out)["lane"]["lanes"]
    assert [x["id"] for x in lanes] == ["lane-2", "lane-1", "lane-0"]


def test_the_knob_is_declared(repo):
    run_cli(repo, "init")
    _code, out, _ = run_cli(repo, "config", "--explain")
    assert "spawn.keep_ended" in out


def test_spawn_run_prunes_before_it_starts_a_lane(tmp_path: Path):
    from types import SimpleNamespace as NS

    from ddflow.api import spawn_run as SRUN

    for i in range(3):
        _lane(tmp_path, f"e-{i}", ended=10.0 + i)
    SRUN._prune(tmp_path, NS(spawn=NS(keep_ended=1)))
    assert [e.lane for e in REG.all_entries(tmp_path)] == ["e-2"]
