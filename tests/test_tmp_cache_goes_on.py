"""A shared cache that a run may not empty does not stop the run
(B-full-tmp-cache-stops-ci-in-a-ddflow-worktree).

A ci run in a worktree of ddflow uses that branch's own copy, which may not write to the real project.
With the cache past its cap, or too many files to count, it wanted to empty it, was refused, and ended
as unavailable, for every lane.
"""

import os
from types import SimpleNamespace

import pytest
from test_tmp_cache_live_runs import full  # noqa: F401  (a fixture)

from ddflow.adapters.unreviewed import UnreviewedWrite
from ddflow.services import tmproot as TR

DAY = 86400.0
REFUSED = "this ddflow is unreviewed code and may not write to the real project"


def _refuse(*_a, **_k):
    raise UnreviewedWrite(REFUSED)


@pytest.mark.parametrize("at", ["the lock", "the rename"])
def test_a_branchs_own_copy_leaves_the_cache_and_goes_on(full, monkeypatch, at):  # noqa: F811
    repo, cfg, tool = full
    if at == "the lock":
        monkeypatch.setattr(TR.TC, "door", _refuse)
    else:
        monkeypatch.setattr(TR.TC, "set_aside", _refuse)
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert len(warnings) == 1 and "installed ddflow" in warnings[0], warnings
    assert TR.trim_cache(repo, cfg) == 0, "nobody to tell: it goes on all the same"


def test_nor_does_what_an_earlier_trim_left(full, monkeypatch):  # noqa: F811
    """Caches out of use and not removed yet are tried again by every run, under the cap too."""
    repo, cfg, tool = full
    cfg.tmp.cache_max_bytes = 10**9
    left = tool.parents[2].with_name("cache.gone-1") / "old"
    left.mkdir(parents=True)
    monkeypatch.setattr(TR.TC.IFS, "rmtree_owned", _refuse)
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and left.exists() and tool.exists()
    assert len(warnings) == 1 and "installed ddflow" in warnings[0], warnings


@pytest.fixture
def later(monkeypatch):
    """Ten days on: what the test makes was last changed ten days ago."""
    now = TR.CLOCK.wall() + 10 * DAY
    clock = SimpleNamespace(wall=lambda: now, monotonic=TR.CLOCK.monotonic)
    monkeypatch.setattr(TR, "CLOCK", clock)
    return now


@pytest.mark.parametrize(
    ("dated", "kept"),
    [(None, False), (400 * DAY, False), (-60.0, True)],
    ids=["old", "dated in the future", "a minute ago"],
)
def test_a_file_dated_in_the_future_is_no_live_run(full, later, dated, kept):  # noqa: F811
    """Tests write such files. One in an old folder kept the cache from being emptied for good."""
    repo, cfg, tool = full
    file = TR.lane_dir(repo, cfg, "other", create=True) / "pytest-of-me" / "pytest-0" / "deep" / "f"
    file.parent.mkdir(parents=True)
    file.write_text("x", encoding="utf-8")
    if dated is not None:
        os.utime(file, (later + dated, later + dated))
    TR.trim_cache(repo, cfg)
    assert tool.exists() is kept


def test_one_that_was_just_written_is_still_a_live_run(full):  # noqa: F811
    repo, cfg, tool = full
    file = TR.lane_dir(repo, cfg, "other", create=True) / "pytest-of-me" / "pytest-0" / "f"
    file.parent.mkdir(parents=True)
    file.write_text("x", encoding="utf-8")
    at = TR.CLOCK.wall()
    for path in (file.parent, file):
        os.utime(path, (at + 400 * DAY, at + 400 * DAY))
    TR.trim_cache(repo, cfg)
    assert tool.exists(), "its date is wrong, and it did change a moment ago"
