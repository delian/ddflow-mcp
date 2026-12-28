"""The shared package caches are not emptied under a run (B-cache-trim-removes-running-ci-hook-envs): a ci run
of another lane has its pre-commit environments there, and failed after a whole suite without them."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.adapters import proc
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
        ("not a pid", True),  # unjudgeable: nothing is taken from a run that may be alive
    ],
    ids=["no such process", "another process", "unjudgeable"],
)
def test_a_run_that_is_gone_keeps_nothing(full, owner, kept):
    repo, cfg, tool = full
    _ci_run(repo, cfg, owner)
    TR.trim_cache(repo, cfg)
    assert tool.exists() is kept


def test_a_run_that_starts_while_the_old_cache_is_removed_keeps_what_it_makes(full, monkeypatch):
    """Removing can take long; the names are free before it begins."""
    repo, cfg, tool = full
    real, new = TR.IFS.rmtree_owned, []

    def slow(child):
        tool.parent.mkdir(parents=True)
        tool.write_bytes(b"new")
        new.append(tool)
        real(child)

    monkeypatch.setattr(TR.IFS, "rmtree_owned", slow)
    TR.trim_cache(repo, cfg)
    assert new and tool.read_bytes() == b"new"
    assert [p.name for p in (TR.shared_root(repo, cfg) / "cache").iterdir()] == ["xdg"]


def test_a_run_that_starts_between_the_look_and_the_move_gets_its_tools_back(full, monkeypatch):
    repo, cfg, tool = full
    from ddflow.services import tmpcache as TC

    real = TC.move_aside

    def begins_then_moved(cache):
        _ci_run(repo, cfg, scratch.owner_line())
        return real(cache)

    monkeypatch.setattr(TC, "move_aside", begins_then_moved)
    assert TR.trim_cache(repo, cfg) == 0 and tool.read_bytes() == b"x" * 100
    assert [p.name for p in (TR.shared_root(repo, cfg) / "cache").iterdir()] == ["xdg"]


def test_a_ci_run_cannot_begin_between_the_look_and_the_move(full, monkeypatch):
    """Its marker waits for the caches' lock: it is seen, or it begins after the move."""
    from ddflow.services import tmpcache as TC

    repo, cfg, _tool = full
    cfg.lease.acquire_timeout_s = 0
    tree = TR.lane_dir(repo, cfg, "other", create=True) / f"{scratch.SCRATCH_PREFIX}abc"
    real, real_door, held = TC.move_aside, TC.door, []

    def moved(cache):
        with TC.door(cache.parent, 0) as mine:
            held.append(mine)
        return real(cache)

    monkeypatch.setattr(TC, "move_aside", moved)
    assert TR.trim_cache(repo, cfg) == 100 and held == [False], "the lock is held for the move"
    taken = []
    monkeypatch.setattr(TC, "door", lambda root, wait: taken.append(root) or real_door(root, wait))
    with TR.active(repo, cfg, "other"):
        scratch._claim_owner(tree)
    assert taken == [TR.shared_root(repo, cfg)] and scratch.owner_marker(tree).exists()


def test_a_test_run_without_a_marker_counts_while_it_changes(full):
    repo, cfg, tool = full
    run = TR.lane_dir(repo, cfg, "other", create=True) / "pytest-of-me" / "pytest-0"
    run.mkdir(parents=True)
    assert TR.trim_cache(repo, cfg) == 0 and tool.exists()
    cfg.ci.timeout_s = -1  # nothing is recent
    assert TR.trim_cache(repo, cfg) == 100 and not tool.exists()


def test_a_trim_removes_nothing_another_one_may_still_give_back(full):
    """Two trims at once: the one that is removing sees only what no run and no trim holds."""
    from ddflow.services import tmpcache as TC

    repo, cfg, tool = full
    cache = TR.shared_root(repo, cfg) / "cache"
    TC.move_aside(cache)
    assert TC.given_up(cache) == []
    TC.put_back(cache)
    assert tool.exists() and [p.name for p in cache.iterdir()] == ["xdg"]
    TC.move_aside(cache)
    TC.give_up(cache)
    assert [p.name for p in TC.given_up(cache)] == ["xdg"] and not tool.exists()


def test_an_entry_that_will_not_move_is_said_and_nothing_is_lost(full, monkeypatch):
    """A `TmpError`, as for any cache that cannot be emptied: a ci run reports it and does not crash."""
    from ddflow.adapters import fs

    repo, cfg, tool = full
    other = TR.shared_root(repo, cfg) / "cache" / "a-first"
    other.mkdir()
    real = fs.LocalFs.replace_path

    def busy(self, src, dst):
        if Path(src).name == "xdg":
            raise PermissionError(13, "Permission denied")
        real(self, src, dst)

    monkeypatch.setattr(fs.LocalFs, "replace_path", busy)
    with pytest.raises(TR.TmpError, match="could not be emptied: Permission denied"):
        TR.trim_cache(repo, cfg)
    assert tool.exists() and other.is_dir(), "what had moved is back"


def test_what_a_cut_short_trim_moved_comes_back_for_a_run(full):
    from ddflow.services import tmpcache as TC

    repo, cfg, tool = full
    TC.move_aside(TR.shared_root(repo, cfg) / "cache")
    _ci_run(repo, cfg, scratch.owner_line())
    assert TR.trim_cache(repo, cfg) == 0 and tool.exists()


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


def test_what_a_cut_short_trim_left_aside_goes_with_the_next(full):
    from ddflow.services import tmpcache as TC  # new with the fix: the others run without it

    repo, cfg, tool = full
    cache = TR.shared_root(repo, cfg) / "cache"
    TC.move_aside(cache)
    assert not tool.exists() and not TC.given_up(cache), "moved, and may still come back"
    assert TR.trim_cache(repo, cfg) == 100 and not list(cache.iterdir())
