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

    def monotonic(self) -> float:
        return self.at


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    made = _Clock()
    monkeypatch.setattr(TR, "CLOCK", made)
    return made


def _run(
    repo: Path, cfg, lane: str, files: int = 0, mark: str = "", name: str = "pytest-0"
) -> Path:
    run = TR.lane_dir(repo, cfg, lane, create=True) / "pytest-of-me" / name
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
    monkeypatch.setattr(TR, "SCAN_MAX_FILES", 10)
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert "could not tell" in warnings[0] and "ddflow work tmp --clean" in warnings[0], warnings


MANY = {  # (runs, files deep in each, files beside its marker, further empty lanes, where files lie)
    "files deep in a run": (1, 30, 0, 0, ""),
    "files beside a marker": (1, 0, 30, 0, ""),
    "runs": (30, 0, 0, 0, ""),
    "lanes": (0, 0, 0, 30, ""),
    "files in a lane": (0, 0, 0, 0, "."),
    "files beside the runs": (0, 0, 0, 0, "pytest-of-me"),
}


@pytest.mark.parametrize("much", MANY.values(), ids=MANY)
def test_the_look_ends_by_the_clock_whatever_there_is_much_of(full, clock, monkeypatch, much):  # noqa: F811
    """Each question put to the clock takes a second here."""
    repo, cfg, tool = full
    cfg.lease.acquire_timeout_s = 20
    runs, deep, beside, lanes, place = much
    if place:
        held = TR.lane_dir(repo, cfg, "old", create=True) / place
        held.mkdir(exist_ok=True)
        for n in range(30):
            (held / f"f{n}").write_text("x", encoding="utf-8")
    for n in range(runs):
        run = _run(repo, cfg, "old", files=deep, name=f"pytest-{n}")
        for m in range(beside):
            (run / f"f{m}").write_text("x", encoding="utf-8")
        if beside:  # it names a process that is gone
            (run / f"{TR.RUN_MARK}999999999").write_text("", encoding="utf-8")
    for n in range(lanes):
        TR.lane_dir(repo, cfg, f"empty{n}", create=True)

    def later() -> float:
        clock.at += 1
        return clock.at

    monkeypatch.setattr(clock, "monotonic", later, raising=False)
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert "could not tell" in warnings[0], warnings


def test_the_next_start_neither_looks_nor_measures_again(full, clock, looks, monkeypatch):  # noqa: F811
    repo, cfg, tool = full
    run = _run(repo, cfg, "old", files=30)
    monkeypatch.setattr(TR, "SCAN_MAX_FILES", 10)
    TR.trim_cache(repo, cfg)
    assert looks == [run]
    measured = []
    monkeypatch.setattr(TR, "usage", lambda *a, **k: measured.append(a) or pytest.fail("measured"))
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert looks == [run] and not measured and "could not tell" in warnings[0]


@pytest.mark.parametrize("moved", [4 * HOUR, -HOUR], ids=["later", "clock set back"])
def test_it_is_remembered_for_a_while_only(full, clock, monkeypatch, moved):  # noqa: F811
    """Not for good, and not when the clock was set back."""
    repo, cfg, tool = full
    _run(repo, cfg, "old", files=30)
    monkeypatch.setattr(TR, "SCAN_MAX_FILES", 10)
    TR.trim_cache(repo, cfg)
    monkeypatch.setattr(TR, "SCAN_MAX_FILES", 1000)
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


def test_asking_the_runs_for_their_age_is_limited_too():
    each = TR.TC.limit(lambda: 0.0, 1.0, 2)
    with pytest.raises(TR.TC.TooMuch):
        TR.TC.newest_first([Path("a"), Path("b"), Path("c")], each)


def test_what_is_out_of_use_already_is_removed_all_the_same(full, clock, monkeypatch):  # noqa: F811
    """The caches a cut short trim left are nobody's, whatever could not be told of the others."""
    repo, cfg, tool = full
    _run(repo, cfg, "old", files=30)
    monkeypatch.setattr(TR, "SCAN_MAX_FILES", 10)
    TR.trim_cache(repo, cfg)
    left = tool.parents[2].with_name("cache.gone-1") / "old"
    left.mkdir(parents=True)
    TR.trim_cache(repo, cfg)
    assert not left.exists() and tool.exists()


def test_every_listing_of_the_runs_of_a_lane_counts(tmp_path):
    """The lane's own folder too: it was listed before, but a slow disk is slow twice."""
    base = tmp_path / "pytest-of-me"
    (base / "pytest-0").mkdir(parents=True)
    for n in range(3):
        (tmp_path / f"f{n}").write_text("x", encoding="utf-8")
    asked: list[int] = []
    runs, unreadable = TR._pytest_runs(tmp_path, lambda: asked.append(1))
    assert runs == [base / "pytest-0"] and not unreadable and len(asked) == 5
    assert TR._pytest_runs(tmp_path / "gone") == ([], [])


@pytest.mark.parametrize("found", ["", "kept while a run uses it"], ids=["no user", "a user"])
def test_a_look_that_ends_too_late_is_remembered_too(full, clock, monkeypatch, found):  # noqa: F811
    """Time ran out in its last step, so nothing stopped it: the caches stay, and nobody looks again."""
    repo, cfg, tool = full
    looks: list[str] = []

    def slow(*_a) -> str:
        looks.append("a look")
        clock.at += float(cfg.lease.acquire_timeout_s)
        return found

    monkeypatch.setattr(TR, "_cache_kept", slow)
    for _ in range(2):
        warnings: list[str] = []
        assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
        assert (found or "took too long") in warnings[0], warnings
    assert looks == ["a look"]


def test_a_start_that_waited_for_the_look_of_another_takes_its_answer(full, clock, monkeypatch):  # noqa: F811
    """Two lanes start together: the second asked for the note before the first had written it."""
    repo, cfg, tool = full
    real = TR.TC.door

    def door(root: Path, wait_s: float):
        TR.TC.remember(root, "could not tell, says the other", clock.wall())
        return real(root, wait_s)

    monkeypatch.setattr(TR.TC, "door", door)
    monkeypatch.setattr(TR, "_cache_kept", lambda *_a: pytest.fail("looked again"))
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert "says the other" in warnings[0], warnings


def _unreadable(monkeypatch, *folders: Path, after: int = 0) -> None:
    """Listing one of ``folders`` is denied, after it was allowed ``after`` times."""
    real, left = Path.iterdir, dict.fromkeys(folders, after)

    def iterdir(self: Path):
        if self in left:
            left[self] -= 1
            if left[self] < 0:
                raise PermissionError(13, "denied")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)


@pytest.mark.parametrize("after", [0, 1], ids=["at once", "at the second look"])
def test_a_lane_folder_nobody_can_list_keeps_the_cache(full, clock, monkeypatch, after):  # noqa: F811
    repo, cfg, tool = full
    run = _run(repo, cfg, "shut")
    _unreadable(monkeypatch, run.parents[1], after=after)
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert "shut" in warnings[0], warnings


def test_a_lane_folder_that_has_gone_holds_nothing(tmp_path):
    assert TR._pytest_runs(tmp_path / "gone", lambda: None) == ([], [])


def test_what_it_says_fits_when_no_run_was_found_yet(full, clock, monkeypatch):  # noqa: F811
    repo, cfg, tool = full
    monkeypatch.setattr(TR, "SCAN_MAX_FILES", 0)
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings) == 0 and tool.exists()
    assert "could not tell" in warnings[0] and "one of 0" not in warnings[0], warnings
