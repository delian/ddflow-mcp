"""XA-spawn-prune: the spawned-lane files are bounded.

Each spawned lane leaves `.ddflow/local/lanes/<lane>.json`, `.log`, `.events.jsonl` (and its home
directory); a `{prompt_file}` plan leaves a brief under `.ddflow/local/spawn/briefs/`. Nothing removed
them. Now `spawn.keep_ended` bounds the lanes (the oldest ENDED lanes' files go first, a live lane is
never touched) and `spawn.brief_max_age_s` the briefs by age; `ddflow spawn status` with no lane
lists the known lanes, newest first, bounded.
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


def test_plan_briefs_older_than_the_age_go_and_fresh_ones_stay(tmp_path: Path):
    from ddflow.api import spawn as api

    d = tmp_path / api.BRIEFS
    d.mkdir(parents=True)
    for i in range(6):
        f = d / f"w-{i}.md"
        f.write_text("b")
        os.utime(f, (1000 + i * 100, 1000 + i * 100))
    gone = api.prune_briefs(tmp_path, max_age_s=250, now=1600.0)
    assert sorted(p.name for p in d.iterdir()) == ["w-4.md", "w-5.md"] and len(gone) == 4


def test_a_burst_of_fresh_briefs_never_pushes_out_a_pending_one(tmp_path: Path):
    """A brief is an input a planned worker may not have read: no count bound removes it."""
    from ddflow.api import spawn as api

    d = tmp_path / api.BRIEFS
    d.mkdir(parents=True)
    for i in range(80):
        (d / f"w-{i}.md").write_text("b")
    assert api.prune_briefs(tmp_path, max_age_s=3600, now=time.time()) == []
    assert len(list(d.iterdir())) == 80


def test_a_plan_that_writes_a_brief_removes_the_aged_ones(tmp_path: Path):
    """Briefs are bounded where they are written, on every route, not only by `spawn --run`."""
    from types import SimpleNamespace as NS

    from ddflow.api import spawn as api
    from ddflow.services.spawn import facts as F
    from ddflow.services.spawn import plan as P

    d = tmp_path / api.BRIEFS
    d.mkdir(parents=True)
    old = d / "w-old.md"
    old.write_text("b")
    os.utime(old, (1000, 1000))
    spec = P.Spec(worker="hermes")
    where, written = api._brief_file(
        tmp_path, spec, NS(argv=[F.PROMPT_FILE]), "the brief", False, 3600
    )
    assert written and Path(where).exists() and not old.exists()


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


def test_a_lane_whose_home_cannot_go_keeps_its_entry_and_the_sweep_goes_on(
    tmp_path: Path, monkeypatch
):
    """A home left behind would be unbounded and unlisted: its entry stays for the next run."""
    from ddflow.infra import fsio

    for i in range(3):
        _lane(tmp_path, f"h-{i}", ended=10.0 + i)
    real = fsio.rmtree_owned
    monkeypatch.setattr(
        fsio, "rmtree_owned", lambda p, **k: None if Path(p).name == "h-0" else real(p, **k)
    )
    assert REG.prune(tmp_path, keep=0, now=time.time()) == ["h-1", "h-2"]
    assert [e.lane for e in REG.all_entries(tmp_path)] == ["h-0"]
    monkeypatch.setattr(fsio, "rmtree_owned", real)
    assert REG.prune(tmp_path, keep=0, now=time.time()) == ["h-0"]
    assert not (tmp_path / REG.DIR / "h-0").exists()


def test_a_removal_error_in_one_lane_does_not_stop_the_others(tmp_path: Path, monkeypatch):
    for i in range(2):
        _lane(tmp_path, f"r-{i}", ended=10.0 + i)
    real = Path.unlink

    def unlink(self, missing_ok=False):
        if self.name == "r-0.log":
            raise PermissionError(self)
        return real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    assert REG.prune(tmp_path, keep=0, now=time.time()) == ["r-1"]
    assert [e.lane for e in REG.all_entries(tmp_path)] == ["r-0"]


def test_no_pruning_error_refuses_the_spawn(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace as NS

    from ddflow.api import spawn_run as SRUN

    def boom(*a, **k):
        raise RuntimeError("symlink loop")

    monkeypatch.setattr(REG, "prune", boom)
    SRUN._prune(tmp_path, NS(spawn=NS(keep_ended=1)))  # returns: the spawn goes on


def test_the_listing_reports_a_dead_supervisor_as_gone_like_status_does(repo):
    import subprocess
    import sys

    run_cli(repo, "init")
    child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    child.wait()
    _lane(repo, "dead", state="running", ended=0.0)
    REG.update(repo, "dead", supervisor_pid=child.pid, supervisor_start="0")
    code, out, err = run_cli(repo, "--json", "spawn", "status")
    assert code == 0, err
    row = json.loads(out)["lane"]["lanes"][0]
    code, one, err = run_cli(repo, "--json", "spawn", "status", "dead")
    assert row["state"] == "gone" == json.loads(one)["lane"]["state"]


def test_the_listing_is_bounded_by_its_knob(repo):
    run_cli(repo, "init")
    for i in range(4):
        _lane(repo, f"k-{i}", ended=100.0 + i)
    run_cli(repo, "config", "spawn.list_rows", "2")
    code, out, err = run_cli(repo, "--json", "spawn", "status")
    assert code == 0, err
    got = json.loads(out)["lane"]
    assert [x["id"] for x in got["lanes"]] == ["k-3", "k-2"] and got["more"] == 2


def test_a_remote_plan_bounds_the_briefs_here_too(tmp_path: Path):
    from types import SimpleNamespace as NS

    from ddflow.api import spawn as api
    from ddflow.services.spawn import facts as F
    from ddflow.services.spawn import plan as P

    d = tmp_path / api.BRIEFS
    d.mkdir(parents=True)
    old = d / "w-old.md"
    old.write_text("b")
    os.utime(old, (1000, 1000))
    where, written = api._brief_file(
        tmp_path, P.Spec(worker="hermes"), NS(argv=[F.PROMPT_FILE]), "the brief", True, 3600
    )
    assert where and not written and not old.exists()


def test_a_zero_age_removes_no_brief(tmp_path: Path):
    """0 is no bound, never "remove every pending brief at the next plan"."""
    from ddflow.api import spawn as api

    d = tmp_path / api.BRIEFS
    d.mkdir(parents=True)
    f = d / "w.md"
    f.write_text("b")
    os.utime(f, (1000, 1000))
    assert api.prune_briefs(tmp_path, max_age_s=0, now=time.time()) == [] and f.exists()


def test_result_and_wait_with_no_lane_still_fail(repo):
    """Only plain `spawn status` lists; a result or a wait names one lane."""
    from ddflow.api import spawn_result as SRES

    run_cli(repo, "init")
    _lane(repo, "one", ended=5.0)
    assert SRES.result(repo, "").exit != 0
    assert SRES.wait(repo, "", timeout_s=0).exit != 0


def test_an_unreadable_lane_directory_is_not_reported_as_no_lanes(repo, monkeypatch):
    run_cli(repo, "init")
    _lane(repo, "one", ended=5.0)

    def unreadable(_repo):
        raise PermissionError("lanes")

    monkeypatch.setattr(REG, "all_entries", unreadable)
    from ddflow.api import spawn_run as SRUN

    out = SRUN.status(repo, "")
    assert out.exit != 0 and "cannot be read" in out.reason


def test_a_missing_lane_directory_is_no_lanes(tmp_path: Path):
    assert REG.all_entries(tmp_path) == []


def test_an_unreadable_lane_directory_raises(tmp_path: Path):
    import pytest

    _lane(tmp_path, "one", ended=5.0)
    d = tmp_path / REG.DIR
    d.chmod(0o000)
    try:
        if os.access(d, os.R_OK):  # root reads anything: nothing to check
            pytest.skip("this user reads an unreadable directory")
        with pytest.raises(OSError):
            REG.all_entries(tmp_path)
    finally:
        d.chmod(0o700)
