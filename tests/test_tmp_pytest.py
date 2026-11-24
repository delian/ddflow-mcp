"""pytest's temp data inside the project, bounded (TMP-pytest-retention, D-project-local-tmp-2026-11-23).

The project's temp folder is where a gate or ci test run makes `tmp_path` (`[tmp].tests_in_project`,
on by default now): a green run's directory is removed at once, a red run's is kept for a bounded
time and count, the run prints what it holds, and the package caches that moved in with it are
bounded too.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import tmproot as TR

ALWAYS = True  # scans the whole package source in one test: no import closure reaches it
HOUR = 3600.0


def _cfg(**knobs) -> Config:
    cfg = Config()
    for k, v in knobs.items():
        setattr(cfg.tmp, k, v)
    return cfg


def _run_dir(base: Path, n: int, *, age_h: float = 0.0, size: int = 10, now: float = 1e9) -> Path:
    d = base / f"pytest-{n}"
    (d / "popen-gw0").mkdir(parents=True)
    (d / "popen-gw0" / "f").write_bytes(b"x" * size)
    t = now - age_h * HOUR
    os.utime(d, (t, t))
    return d


@pytest.fixture
def lane(tmp_path):
    repo = tmp_path / "proj"
    d = TR.lane_dir(repo, Config(), "me", create=True)
    base = d / "pytest-of-user"
    base.mkdir()
    return repo, base


# -- the knobs ----------------------------------------------------------------------------


def test_the_test_data_now_lives_in_the_project_and_the_bounds_have_defaults():
    t = Config().tmp
    assert t.tests_in_project is True and t.cache_in_project is True
    assert t.pytest_keep == 1 and t.keep_failed_hours == 24
    assert t.cache_max_bytes == 10 * 1024**3


# -- what a finished run leaves ------------------------------------------------------------


def test_a_green_runs_directory_is_removed_at_once(lane):
    repo, base = lane
    cur = _run_dir(base, 7)
    got = TR.finish_pytest_run(repo, _cfg(), cur, green=True, now=1e9)
    assert not cur.exists() and got.removed == (cur.name,) and got.kept == ()


def test_a_red_runs_directory_is_kept_and_the_older_ones_beyond_the_count_go(lane):
    repo, base = lane
    old = _run_dir(base, 5, age_h=3)
    older = _run_dir(base, 4, age_h=5)
    cur = _run_dir(base, 6)
    got = TR.finish_pytest_run(repo, _cfg(pytest_keep=1), cur, green=False, now=1e9)
    assert cur.exists() and not old.exists() and not older.exists()
    assert got.kept == (cur.name,) and set(got.removed) == {"pytest-5", "pytest-4"}
    two = TR.finish_pytest_run(repo, _cfg(pytest_keep=2), _run_dir(base, 8), green=False, now=1e9)
    assert two.kept == ("pytest-8", "pytest-6") and not (base / "pytest-4").exists()


def test_a_red_run_is_not_kept_past_keep_failed_hours_and_zero_keeps_none(lane):
    repo, base = lane
    stale = _run_dir(base, 3, age_h=30)
    cur = _run_dir(base, 4)
    TR.finish_pytest_run(repo, _cfg(pytest_keep=5, keep_failed_hours=24), cur, green=False, now=1e9)
    assert cur.exists() and not stale.exists()
    TR.finish_pytest_run(repo, _cfg(pytest_keep=0), cur, green=False, now=1e9)
    assert not cur.exists()


def test_only_pytest_run_directories_under_the_project_temp_are_ever_removed(tmp_path, lane):
    repo, base = lane
    (base / "popen-gw3").mkdir()  # not a run directory
    (base / "notes.txt").write_text("keep")
    cur = _run_dir(base, 9)
    TR.finish_pytest_run(repo, _cfg(), cur, green=True, now=1e9)
    assert (base / "popen-gw3").is_dir() and (base / "notes.txt").exists()
    outside = _run_dir(tmp_path / "elsewhere", 1)  # system temp, someone else's: never touched
    got = TR.finish_pytest_run(repo, _cfg(), outside, green=True, now=1e9)
    assert outside.exists() and got.removed == () and got.skipped


def test_a_run_of_the_same_lane_that_is_still_going_is_never_removed(lane):
    """The collision of B4bb3c23c45: a run that ends first must not remove the directory a
    concurrent run of the lane is still using (the pin recipes run at once)."""
    repo, base = lane
    other = _run_dir(base, 3, age_h=1)
    (other / f"{TR.RUN_MARK}{os.getpid()}").write_text("")  # a live process: this one
    gone = _run_dir(base, 2, age_h=2)
    (gone / f"{TR.RUN_MARK}999999999").write_text("")  # a process that is not there
    cur = _run_dir(base, 4)
    got = TR.finish_pytest_run(repo, _cfg(pytest_keep=0), cur, green=True, now=1e9)
    assert other.exists() and not gone.exists() and not cur.exists()
    assert "pytest-3" not in got.removed and TR.run_in_progress(other)
    assert not TR.run_in_progress(gone)


def test_the_run_prints_one_line_with_what_it_holds(lane):
    repo, base = lane
    cur = _run_dir(base, 2, size=2048)
    got = TR.finish_pytest_run(repo, _cfg(), cur, green=False, now=1e9)
    assert got.bytes == 2048 and got.files == 1
    assert got.line().startswith("tmp: pytest-2 holds 2.0 KiB in 1 file") and "kept" in got.line()
    assert "\n" not in got.line()


def test_two_lanes_never_share_a_root(tmp_path):
    repo = tmp_path / "proj"
    a = TR.lane_dir(repo, Config(), "lane-a")
    b = TR.lane_dir(repo, Config(), "lane-b")
    assert a != b and not a.is_relative_to(b) and not b.is_relative_to(a)


# -- the caches that moved in ---------------------------------------------------------------


def test_a_cache_past_its_cap_is_emptied_not_refused(tmp_path):
    repo = tmp_path / "proj"
    cache = TR.shared_root(repo, Config()) / "cache" / "uv"
    cache.mkdir(parents=True)
    (cache / "wheel").write_bytes(b"x" * 600)
    assert TR.trim_cache(repo, _cfg(cache_max_bytes=1000)) == 0  # under the cap: left alone
    assert (cache / "wheel").exists()
    freed = TR.trim_cache(repo, _cfg(cache_max_bytes=500))
    assert freed == 600 and not (cache / "wheel").exists()  # a cache is regenerable
    assert TR.trim_cache(repo, _cfg(cache_in_project=False)) == 0


# -- the fixes that make the suite hold up there ------------------------------------------------


def test_onboard_does_not_look_for_a_repository_above_a_git_ceiling(tmp_path, monkeypatch):
    import subprocess

    from ddflow.api import onboard as OB

    outer = tmp_path / "outer"
    inner = outer / ".ddflow" / "local" / "tmp" / "lane" / "fixture"
    inner.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(outer)], check=True)
    assert OB._not_a_repository(inner) is False  # git itself finds the outer repository
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(outer / ".ddflow" / "local" / "tmp"))
    assert OB._not_a_repository(inner) is True


def test_an_integrator_job_is_found_by_its_command_as_the_log_wrote_it(monkeypatch):
    """A repository under a home directory has its path redacted in the job's logged command; the
    job is still the integrator's (else a second one starts for every call)."""
    from types import SimpleNamespace

    from ddflow.services import lanerelease as LR
    from ddflow.services import redact_report

    repo = Path("/home/someone/src/proj")
    full = LR.integrator_command(repo)
    logged = redact_report.redactor("log").text(full).text
    assert logged != full  # the path went
    job = SimpleNamespace(command=logged)
    st = SimpleNamespace(jobs={"J1": job})
    monkeypatch.setattr(LR.J, "status", lambda j: SimpleNamespace(state="running"))
    assert LR.live_jobs(repo, st) == [job]
