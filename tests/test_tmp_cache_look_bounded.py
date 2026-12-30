"""B-lane-supervisor-slow-first-start: before the shared caches are emptied ddflow looks for a run that uses
them, in every lane's temp folder. On a quiet host with nine million old files there, that took minutes at
each start of a lane, gave up, and began anew at the next start."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_tmp_cache_live_runs import full  # noqa: F401  (a fixture)

from ddflow.adapters import proc
from ddflow.services import tmproot as TR

DAY = 86400.0
HOUR = 3600.0


class _Clock:
    """Time that moves when it is told to, ten days after the test made its files."""

    def __init__(self) -> None:
        self.at = TR.CLOCK.wall() + 10 * DAY

    def wall(self) -> float:
        return self.at

    monotonic = wall


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    made = _Clock()
    monkeypatch.setattr(TR, "CLOCK", made)
    return made


def _run(repo: Path, cfg, lane: str, files: int = 0, mark: str = "") -> Path:
    run = TR.lane_dir(repo, cfg, lane, create=True) / "pytest-of-me" / "pytest-0"
    (run / "deep").mkdir(parents=True)
    for n in range(files):
        (run / "deep" / f"f{n}").write_text("x", encoding="utf-8")
    if mark:
        (run / f"{TR.RUN_MARK}{mark}").write_text("", encoding="utf-8")
    return run


@pytest.fixture
def looks(monkeypatch) -> list[Path]:
    """The folders whose files were looked at one by one."""
    seen: list[Path] = []
    real = TR._changed_within
    monkeypatch.setattr(
        TR, "_changed_within", lambda d, *a, **k: seen.append(d) or real(d, *a, **k)
    )
    return seen


def test_a_look_that_would_take_too_long_keeps_the_cache(full, clock, monkeypatch):  # noqa: F811
    repo, cfg, tool = full
    _run(repo, cfg, "old", files=30)
    monkeypatch.setattr(TR, "LOOK_ENTRIES", 10)
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert "could not tell" in warnings[0] and "ddflow work tmp --clean" in warnings[0], warnings


def test_the_look_ends_by_the_clock_too(full, clock, monkeypatch):  # noqa: F811
    repo, cfg, tool = full
    _run(repo, cfg, "old", files=30)
    monkeypatch.setattr(TR, "LOOK_S", -1.0)
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert "could not tell" in warnings[0], warnings


def test_the_next_start_neither_looks_nor_measures_again(full, clock, looks, monkeypatch):  # noqa: F811
    repo, cfg, tool = full
    run = _run(repo, cfg, "old", files=30)
    monkeypatch.setattr(TR, "LOOK_ENTRIES", 10)
    TR.trim_cache(repo, cfg)
    assert looks == [run]
    measured = []
    monkeypatch.setattr(TR, "usage", lambda *a, **k: measured.append(a) or pytest.fail("measured"))
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert looks == [run] and not measured and "could not tell" in warnings[0]


@pytest.mark.parametrize("moved", [2 * HOUR, -HOUR], ids=["later", "clock set back"])
def test_it_is_remembered_for_a_while_only(full, clock, monkeypatch, moved):  # noqa: F811
    """Not for good, and not when the clock was set back."""
    repo, cfg, tool = full
    _run(repo, cfg, "old", files=30)
    monkeypatch.setattr(TR, "LOOK_ENTRIES", 10)
    TR.trim_cache(repo, cfg)
    monkeypatch.setattr(TR, "LOOK_ENTRIES", 1000)
    clock.at += moved
    assert TR.trim_cache(repo, cfg) == 100 and not tool.exists()


def test_a_note_nobody_can_read_is_no_answer(full, clock, monkeypatch):  # noqa: F811
    repo, cfg, tool = full
    TR.lane_dir(repo, cfg, "old", create=True)
    (TR.shared_root(repo, cfg) / TR.TC._LOOKED).write_text("garbage", encoding="utf-8")
    assert TR.trim_cache(repo, cfg) == 100 and not tool.exists()


def test_a_run_that_left_its_marker_is_found_before_any_file_is_looked_at(full, clock, looks):  # noqa: F811
    repo, cfg, tool = full
    _run(repo, cfg, "aa-old", files=30)
    _run(repo, cfg, "zz-live", mark=str(proc.current_pid()))
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert not looks and "zz-live/pytest-0" in warnings[0], warnings


def test_the_newest_unmarked_run_is_looked_at_first(full, clock, looks):  # noqa: F811
    """One in progress is found without the old ones."""
    repo, cfg, _tool = full
    old, new = _run(repo, cfg, "aa", files=5), _run(repo, cfg, "zz", files=5)
    while new.stat().st_mtime_ns <= old.stat().st_mtime_ns:
        new.touch()
    TR.trim_cache(repo, cfg)
    assert looks == [new, old]


def test_a_quiet_host_with_few_files_empties_the_cache_as_before(full, clock):  # noqa: F811
    repo, cfg, tool = full
    _run(repo, cfg, "old", files=5)
    assert TR.trim_cache(repo, cfg) == 100 and not tool.exists()
