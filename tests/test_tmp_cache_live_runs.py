"""The shared package caches are not emptied under a run (B-cache-trim-removes-running-ci-hook-envs): a ci run
of another lane has its pre-commit environments there, and failed after a whole suite without them."""

from __future__ import annotations

from itertools import chain, repeat
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from ddflow.adapters import proc
from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.adapters.fsio import LockTimeout
from ddflow.config import Config
from ddflow.services import tmproot as TR
from ddflow.services.ci import scratch


@pytest.fixture
def full(tmp_path):
    """A project whose cache is past its cap: (repo, cfg, a tool in the cache)."""
    repo, cfg = tmp_path / "proj", Config()
    cfg.tmp.cache_max_bytes = 10
    tool = TR.shared_root(repo, cfg) / "cache" / "xdg" / "pre-commit" / "tool"
    tool.parent.mkdir(parents=True)
    tool.write_bytes(b"x" * 100)
    return repo, cfg, tool


def _ci_run(repo: Path, cfg: Config, owner: str) -> Path:
    tree = TR.lane_dir(repo, cfg, "other", create=True) / f"{scratch.SCRATCH_PREFIX}abc"
    tree.mkdir()
    marker = scratch.owner_marker(tree)
    marker.write_text(owner + "\n", encoding="utf-8")
    return marker


def test_a_live_ci_run_of_another_lane_keeps_its_tools(full):
    repo, cfg, tool = full
    marker = _ci_run(repo, cfg, scratch.owner_line())
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert "other/ddflow-ci.abc" in warnings[0] and "kept" in warnings[0], warnings
    marker.unlink()
    assert TR.trim_cache(repo, cfg, []) == 100 and not tool.exists(), "emptied once it ended"


def test_so_does_a_live_test_run(full):
    repo, cfg, tool = full
    run = TR.lane_dir(repo, cfg, "other", create=True) / "pytest-of-me" / "pytest-0"
    run.mkdir(parents=True)
    mark = run / f"{TR.RUN_MARK}{proc.current_pid()}"
    mark.write_text("", encoding="utf-8")
    assert TR.trim_cache(repo, cfg) == 0 and tool.exists()
    mark.rename(run / f"{TR.RUN_MARK}999999999")  # the process is gone
    assert TR.trim_cache(repo, cfg) == 100 and not tool.exists()


@pytest.mark.parametrize(
    ("owner", "kept"),
    [
        ("999999999 1", False),  # nobody has that pid
        (f"{proc.current_pid()} 1", False),  # its pid went to another process
        ("\N{SUPERSCRIPT TWO}", True),  # a digit, and no number
        ("not a pid", True),  # unjudgeable: nothing is taken from a run that may be alive
    ],
    ids=["no such process", "another process", "no number", "unjudgeable"],
)
def test_a_run_that_is_gone_keeps_nothing(full, owner, kept):
    repo, cfg, tool = full
    _ci_run(repo, cfg, owner)
    TR.trim_cache(repo, cfg)
    assert tool.exists() is kept


def test_a_run_that_starts_while_the_old_cache_is_removed_keeps_what_it_makes(full, monkeypatch):
    """Removing can take long; the name is free before it begins."""
    repo, cfg, tool = full
    real, new = TR.IFS.rmtree_owned, []

    def slow(child):
        tool.parent.mkdir(parents=True)
        tool.write_bytes(b"new")
        new.append(tool)
        real(child)

    monkeypatch.setattr(TR.IFS, "rmtree_owned", slow)
    assert TR.trim_cache(repo, cfg) == 100
    assert new and tool.read_bytes() == b"new"
    assert [p.name for p in TR.shared_root(repo, cfg).glob("cache*") if p.is_dir()] == ["cache"]


def test_a_writer_that_makes_the_cache_anew_at_once_is_no_error(full, monkeypatch):
    from ddflow.adapters import fs

    repo, cfg, tool = full
    real = fs.LocalFs.replace_path

    def then_written(self, src, dst):
        real(self, src, dst)
        tool.parent.mkdir(parents=True)

    monkeypatch.setattr(fs.LocalFs, "replace_path", then_written)
    assert TR.trim_cache(repo, cfg) == 100 and tool.parent.is_dir()


def test_a_ci_run_cannot_begin_between_the_look_and_the_rename(full, monkeypatch):
    """Its marker waits for the caches' lock: it is seen, or it begins after."""
    from ddflow.services import tmpcache as TC

    repo, cfg, _tool = full
    tree = TR.lane_dir(repo, cfg, "other", create=True) / f"{scratch.SCRATCH_PREFIX}abc"
    real, real_door, asked = TC.set_aside, TC.door, []

    def at_the_rename(cache):
        with pytest.raises(LockTimeout), TC.door(cache.parent, 0):
            pass
        real(cache)

    monkeypatch.setattr(TC, "set_aside", at_the_rename)
    assert TR.trim_cache(repo, cfg) == 100
    monkeypatch.setattr(TC, "door", lambda root, wait: asked.append(root) or real_door(root, wait))
    with TR.active(repo, cfg, "other"):
        scratch._claim_owner(tree)
    assert asked == [TR.shared_root(repo, cfg)] and scratch.owner_marker(tree).exists()


def test_a_look_longer_than_a_ci_run_waits_for_the_lock_renames_nothing(full, monkeypatch):
    """That run went on without the lock: its marker may have come after the look at its lane."""
    repo, cfg, tool = full
    ticks = chain([0.0], repeat(float(cfg.lease.acquire_timeout_s)))
    monkeypatch.setattr(TR, "CLOCK", NS(wall=CLOCK.wall, monotonic=lambda: next(ticks)))
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert "took too long" in warnings[0]


@pytest.mark.parametrize("trouble", [LockTimeout("cache.lock", 0), PermissionError(13, "denied")])
def test_a_lock_that_cannot_be_had_stops_no_ci_run(full, monkeypatch, trouble):
    from ddflow.services import tmpcache as TC

    def door(*_a):
        raise trouble

    repo, cfg, _tool = full
    tree = TR.lane_dir(repo, cfg, "other", create=True) / f"{scratch.SCRATCH_PREFIX}abc"
    monkeypatch.setattr(TC, "door", door)
    with TR.active(repo, cfg, "other"):
        assert scratch._claim_owner(tree).exists(), "its marker is left all the same"


def test_a_test_run_without_a_marker_counts_while_it_changes(full):
    repo, cfg, tool = full
    run = TR.lane_dir(repo, cfg, "other", create=True) / "pytest-of-me" / "pytest-0"
    run.mkdir(parents=True)
    assert TR.trim_cache(repo, cfg) == 0 and tool.exists()
    cfg.ci.timeout_s = -1  # nothing is recent
    assert TR.trim_cache(repo, cfg) == 100 and not tool.exists()


def test_a_folder_of_test_runs_that_cannot_be_listed_may_hold_one(full, monkeypatch):
    repo, cfg, tool = full
    runs = TR.lane_dir(repo, cfg, "other", create=True) / "pytest-of-me"
    runs.mkdir()
    real = Path.iterdir

    def denied(path):
        if path == runs:
            raise PermissionError(13, "denied")
        return real(path)

    monkeypatch.setattr(Path, "iterdir", denied)
    assert TR.trim_cache(repo, cfg) == 0 and tool.exists()


@pytest.mark.parametrize("at", ["lock", "rename"])
def test_a_cache_that_cannot_be_taken_is_said_and_stays_whole(full, monkeypatch, at):
    """A `TmpError`, as for any cache that cannot be emptied: a ci run reports it and does not crash."""
    from ddflow.services import tmpcache as TC

    def denied(*_a):
        raise PermissionError(13, "Permission denied")

    repo, cfg, tool = full
    monkeypatch.setattr(TC, "door" if at == "lock" else "set_aside", denied)
    with pytest.raises(TR.TmpError, match="could not be emptied: Permission denied"):
        TR.trim_cache(repo, cfg)
    assert tool.exists()


def test_what_a_cut_short_trim_left_goes_with_the_next_and_a_link_is_not_followed(full, tmp_path):
    from ddflow.services import tmpcache as TC

    repo, cfg, tool = full
    root = TR.shared_root(repo, cfg)
    TC.set_aside(root / "cache")
    precious = tmp_path / "precious"
    (precious / "kept").mkdir(parents=True)
    (root / f"{TC._GONE}link").symlink_to(precious, target_is_directory=True)
    _ci_run(repo, cfg, scratch.owner_line())  # nobody uses what is out of use
    assert not tool.exists() and len(TC.out_of_use(root / "cache")) == 1
    TR.trim_cache(repo, cfg)
    assert TC.out_of_use(root / "cache") == [] and (precious / "kept").is_dir()
