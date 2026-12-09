"""B-control-lane-tmp-regrows-over-cap: scratch of a run that was killed or timed out is reaped
(its owner pid is dead), the cap check reaps before it refuses, and `work tmp` says OVER CAP only
when the measured size is past the cap."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services import tmproot as TR
from ddflow.services.ci import scratch as SC
from ddflow.surfaces.declared import work as WORK

DEAD_PID = 4194999  # above pid_max on Linux: never alive


def _cfg(cap: int) -> Config:
    cfg = Config()
    cfg.tmp.max_bytes = cap
    cfg.tmp.cache_in_project = False
    return cfg


def _run(base: Path, n: int, pid: int, size: int = 1000) -> Path:
    d = base / f"pytest-{n}"
    (d / "popen-gw0").mkdir(parents=True)
    (d / "popen-gw0" / "f").write_bytes(b"x" * size)
    (d / f".run-{pid}").write_text("")
    return d


def _rule() -> TR.ScratchRule:
    return TR.ScratchRule(CI.SCRATCH_PREFIX, CI.owner_marker, lambda tree: None)


@pytest.fixture
def lane(tmp_path):
    repo = tmp_path / "proj"
    cfg = _cfg(500)
    d = TR.lane_dir(repo, cfg, "me", create=True)
    base = d / "pytest-of-user"
    base.mkdir()
    return repo, cfg, d, base


def test_over_cap_with_only_dead_scratch_is_reaped_then_admitted(lane):
    repo, cfg, _d, base = lane
    dead = _run(base, 1, DEAD_PID)
    with TR.active(repo, cfg, "me"):
        TR.ensure_room_active(_rule())  # fails on the unfixed code: refused as over the cap
    assert not dead.exists()


def test_over_cap_with_unowned_usage_refuses_and_touches_no_live_run(lane):
    repo, cfg, d, base = lane
    live = _run(base, 2, os.getpid())
    (d / "other").mkdir()
    (d / "other" / "f").write_bytes(b"x" * 5000)  # not a run: counts, nothing may remove it
    with TR.active(repo, cfg, "me"), pytest.raises(TR.TmpError):
        TR.ensure_room_active(_rule())
    assert live.exists() and (d / "other" / "f").exists()


def test_merge_tree_exit_reaps_the_dead_runs_scratch(lane):
    repo, cfg, _d, base = lane
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
        check=True,
    )
    cfg.tmp.max_bytes = 10**9
    dead = _run(base, 3, DEAD_PID)
    live = _run(base, 4, os.getpid())
    with TR.active(repo, cfg, "me"):
        with SC.merge_tree(repo, "HEAD", "") as (tree, _why):
            assert tree is not None
            assert dead.exists()  # reaped when the run ends, not while it is going
    assert not dead.exists() and live.exists()


def test_report_says_over_only_when_the_size_is_past_the_cap(monkeypatch, tmp_path):
    cfg = _cfg(10**9)
    seen = {}

    def fake_usage(path, **kw):
        seen.update(kw)
        return TR.Usage(bytes=1000, files=3, error="a listing changed while it was read")

    monkeypatch.setattr(TR, "usage", fake_usage)
    rep = TR.report(tmp_path / "proj", cfg, "me")
    assert rep["over"] is False  # 1000 bytes is not past 1e9; fails on the unfixed code
    assert rep["unmeasured"] and seen.get("tolerant") is True
    monkeypatch.setattr(TR, "usage", lambda p, **kw: TR.Usage(bytes=2 * 10**9, files=3))
    assert TR.report(tmp_path / "proj", cfg, "me")["over"] is True


def test_the_label_names_an_unmeasurable_folder_not_over_cap():
    base = {
        "lane": "me",
        "lane_dir": "/x",
        "system": False,
        "files": 1,
        "bytes": 5,
        "cap": 100,
        "top": [],
        "truncated": True,
    }
    unmeasured = NS(data={**base, "over": False, "unmeasured": "scan stopped"})
    text = WORK._tmp_text(unmeasured, {})
    assert "OVER CAP" not in text and "NOT MEASURED" in text
    over = NS(data={**base, "over": True, "unmeasured": ""})
    assert "OVER CAP" in WORK._tmp_text(over, {})


def test_a_run_that_dies_inside_the_tree_is_still_reaped_and_the_deferred_runner_uses_it(lane):
    """The deferred runner (`cirun.deferred`) enters this same `merge_tree`; a command that raises
    (a timeout surfacing as an error) leaves the dead owner's pytest directory no longer."""
    from ddflow.api import cirun

    assert cirun.merge_tree is SC.merge_tree
    repo, cfg, _d, base = lane
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
        check=True,
    )
    cfg.tmp.max_bytes = 10**9
    dead = _run(base, 5, DEAD_PID)
    with TR.active(repo, cfg, "me"), pytest.raises(TimeoutError):
        with cirun.merge_tree(repo, "HEAD", "") as (tree, _why):
            assert tree is not None
            raise TimeoutError("the run was killed")
    assert not dead.exists()


def test_a_partial_count_already_past_the_cap_is_over_even_if_the_scan_failed(
    monkeypatch, tmp_path
):
    """Bytes counted before a failure are a lower bound: past the cap they prove it is over."""
    monkeypatch.setattr(TR, "usage", lambda p, **kw: TR.Usage(bytes=2000, files=3, error="gone"))
    rep = TR.report(tmp_path / "proj", _cfg(1000), "me")
    assert rep["over"] is True and rep["unmeasured"] == "gone"


def test_a_live_runs_own_scratch_over_the_cap_does_not_refuse_the_next_check(lane):
    """The whole-suite run's own pytest session (~5.5 GB) must not make the probe or retry that
    follows it 'unavailable'; the run that owns it is alive and bounded by its own settings."""
    repo, cfg, _d, base = lane
    live = _run(base, 6, os.getpid(), size=5000)  # 10x the 500 byte cap, owner alive
    with TR.active(repo, cfg, "me"):
        TR.ensure_room_active(_rule())  # fails on the unfixed code: refused
    assert live.exists()


def test_kept_red_runs_are_shed_for_the_cap_but_live_ones_are_not(lane):
    repo, cfg, _d, base = lane
    red = base / "pytest-7"  # a finished red run: no marker, kept for a post-mortem
    (red / "popen-gw0").mkdir(parents=True)
    (red / "popen-gw0" / "f").write_bytes(b"x" * 5000)
    live = _run(base, 8, os.getpid(), size=100)
    with TR.active(repo, cfg, "me"):
        TR.ensure_room_active(_rule())
    assert not red.exists() and live.exists()


def test_a_lane_over_the_cap_with_unowned_usage_that_cannot_be_shed_still_refuses(lane):
    repo, cfg, d, _base = lane
    (d / "ddflow-ci.stuck").mkdir()
    (d / "ddflow-ci.stuck" / "f").write_bytes(b"x" * 5000)  # no marker: owner unjudgeable
    (d / "other").mkdir()
    (d / "other" / "f").write_bytes(b"x" * 5000)  # not a run: nothing may remove it
    with TR.active(repo, cfg, "me"), pytest.raises(TR.TmpError):
        TR.ensure_room_active(_rule())
    assert (d / "ddflow-ci.stuck" / "f").exists() and (d / "other" / "f").exists()


def test_a_kept_red_run_is_not_shed_when_the_live_allowance_already_makes_room(lane):
    """Evidence is given up only when the live discount is not enough (B-control-lane-...)."""
    repo, cfg, _d, base = lane
    live = _run(base, 9, os.getpid(), size=5000)
    red = base / "pytest-10"
    (red / "popen-gw0").mkdir(parents=True)
    (red / "popen-gw0" / "f").write_bytes(b"x" * 100)  # unowned 100 B fits the 500 B cap
    with TR.active(repo, cfg, "me"):
        TR.ensure_room_active(_rule())
    assert live.exists() and red.exists()


def test_a_file_guard_hit_is_over_even_when_an_error_was_also_seen(monkeypatch, tmp_path):
    monkeypatch.setattr(
        TR, "usage", lambda p, **kw: TR.Usage(bytes=1, files=9, truncated=True, error="EACCES")
    )
    assert TR.report(tmp_path / "proj", _cfg(1000), "me")["over"] is True
