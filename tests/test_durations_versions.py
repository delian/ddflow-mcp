"""The guard budget is judged by timings of the test files as they are now (Bfin0durmix).

The store has the runs of every branch on the machine. After a guard was made cheaper the branches
without the change went on adding slow samples, and main stayed red; old fast ones could as well
hide a guard that got slower. A sample names the version of the file it timed. None of the ways to
use that to hide a real slowdown may work: each has a test here.
"""

from __future__ import annotations

import json
import random
import shlex
import statistics
import subprocess
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import durations as DU
from ddflow.services import durations_handoff as DH
from ddflow.services.ci import guards as GD
from ddflow.services.perf.testtimes import TestCase

GUARD = "tests/test_g.py"
OLD, NEW = "ALWAYS = True\n", "ALWAYS = True\nNEW = 1\n"


@pytest.fixture
def cfg() -> Config:
    cfg = Config()
    cfg.ci.guard_budget_s = 200
    cfg.ci.always_tests = [GUARD]
    return cfg


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    (tmp_path / "tests").mkdir()
    (tmp_path / GUARD).write_text(OLD)
    return tmp_path


def _version(text: str) -> str:
    return DU.version_of(text.encode())


def _runs(tree: Path, cfg: Config, text: str | None, *runs: tuple[float, float | None]) -> dict:
    """Runs of the guard with content ``text`` (None: a run that names no version)."""
    named = {} if text is None else {GUARD: _version(text)}
    for seconds, share in runs:
        case = TestCase("tests.test_g.test_a", GUARD, seconds)
        got = DU.record_cases(tree, [case], cfg=cfg, throttled=share, versions=named)
        assert got["status"] == "recorded"
    return DU.load(tree)["files"][GUARD]


def _tier(tree: Path, cfg: Config) -> GD.Tier:
    return GD.tier(cfg, tree, tree_files=[])


def _cost(tree: Path, cfg: Config) -> float:
    (guard,) = [g for g in _tier(tree, cfg).guards if g.path == GUARD]
    assert guard.seconds is not None
    return guard.seconds


def _slow(n: int, seconds: float = 100) -> list[tuple[float, float]]:
    return [(seconds, 0.0)] * n


def _lands(tree: Path, cfg: Config, text: str) -> None:
    """The project's file becomes ``text``."""
    (tree / GUARD).write_text(text)


def test_three_runs_since_it_landed_make_a_cheaper_guard_cheap(tree, cfg):
    _runs(tree, cfg, OLD, *_slow(5))
    _lands(tree, cfg, NEW)
    for seconds in (10, 14):
        _runs(tree, cfg, NEW, (seconds, 0.0))
        assert _cost(tree, cfg) == 100, "one or two lucky runs bring nothing down"
    assert _tier(tree, cfg).older == [GUARD]
    _runs(tree, cfg, NEW, (12, 0.0))
    assert _cost(tree, cfg) == 12 and not _tier(tree, cfg).older
    _runs(tree, cfg, OLD, *_slow(9))
    assert _cost(tree, cfg) == 12, (
        "other branches' runs of the old file neither count nor crowd out"
    )


def test_a_higher_time_counts_at_once(tree, cfg):
    other = "tests/test_h.py"
    (tree / other).write_text(OLD)
    cfg.ci.always_tests = [GUARD, other]
    DU.record_cases(tree, [TestCase("t.b", other, 50)], cfg=cfg, throttled=0.0)
    _runs(tree, cfg, OLD, *_slow(5, 10))
    assert _tier(tree, cfg).serial_s == 60
    _lands(tree, cfg, NEW)
    _runs(tree, cfg, NEW, (190, 0.0))
    got = _tier(tree, cfg)
    assert got.serial_s == 240 > got.budget_s
    assert "move the dearest" in "\n".join(GD.listing(got))


def test_a_file_that_goes_back_does_not_bring_its_old_times_back(tree, cfg):
    _runs(tree, cfg, OLD, *_slow(5, 10))
    _lands(tree, cfg, NEW)
    _runs(tree, cfg, NEW, *_slow(5, 90))
    _lands(tree, cfg, OLD)
    assert _cost(tree, cfg) == 90
    _runs(tree, cfg, OLD, *_slow(2, 90))
    assert _cost(tree, cfg) == 90


def test_times_from_before_a_file_landed_do_not_bring_its_cost_down(tree, cfg):
    """A branch timed it, the product got slower on main, the branch landed."""
    _runs(tree, cfg, NEW, *_slow(3, 10))
    _runs(tree, cfg, OLD, *_slow(5, 90))
    _lands(tree, cfg, NEW)
    assert _cost(tree, cfg) == 90
    _runs(tree, cfg, NEW, (90, 0.0))
    assert _cost(tree, cfg) == 90


def test_runs_that_name_no_version_count_for_the_projects_own(tree, cfg):
    """Slow runs handed over by an older ddflow must not go unseen for ever."""
    _runs(tree, cfg, OLD, *_slow(5, 10))
    _runs(tree, cfg, None, *_slow(3, 90))
    assert _cost(tree, cfg) == 90


def test_a_slower_product_shows_in_an_unchanged_test_file(tree, cfg):
    _runs(tree, cfg, OLD, *_slow(5, 10))
    _runs(tree, cfg, OLD, *_slow(3, 90))
    assert _cost(tree, cfg) == 90


@pytest.mark.parametrize("seconds", [30, 400])
def test_throttled_runs_never_move_the_cost(tree, cfg, seconds):
    _runs(tree, cfg, OLD, *_slow(5))
    _lands(tree, cfg, NEW)
    _runs(tree, cfg, NEW, *[(seconds, 0.9)] * 6)
    assert _cost(tree, cfg) == 100 and _tier(tree, cfg).older == [GUARD]


def test_an_edit_does_not_clear_the_cost_and_the_listing_says_what_judged_it(tree, cfg):
    _runs(tree, cfg, OLD, *_slow(3))
    _lands(tree, cfg, NEW)
    got = _tier(tree, cfg)
    assert _cost(tree, cfg) == 100 and got.older == [GUARD] and not got.unmeasured
    line = (
        "1 guard(s) judged with the runs of all versions of the file, each with fewer than 3 "
        f"usable runs since its file landed: {GUARD}"
    )
    assert line in GD.listing(got)
    assert got.evidence()["other_versions"] == 1


def test_a_dear_run_is_not_forgotten_by_an_edit(tree, cfg):
    _runs(tree, cfg, OLD, (10, 0.0), (150, 0.0))
    assert _cost(tree, cfg) == 150
    _lands(tree, cfg, NEW)
    _runs(tree, cfg, NEW, *_slow(2, 10))
    assert _cost(tree, cfg) == 150, "it stood before the edit; three runs bring it down"
    _runs(tree, cfg, NEW, *_slow(1, 10))
    assert _cost(tree, cfg) == 10


def test_a_short_history_does_not_let_one_run_bring_the_cost_down(tree, cfg):
    _runs(tree, cfg, OLD, (100, 0.0), (1, 0.0))
    assert _cost(tree, cfg) == 100
    _runs(tree, cfg, NEW, *_slow(5, 1))
    assert _cost(tree, cfg) == 100, "nor do the runs of a version the project does not have"
    _runs(tree, cfg, OLD, (1, 0.0))
    assert _cost(tree, cfg) == 1, "three runs of its own do: 100, 1 and 1"


def test_a_store_that_keeps_fewer_runs_than_it_takes_still_needs_three(tree, cfg):
    cfg.suites.durations_keep = 1
    _runs(tree, cfg, OLD, *_slow(2))
    _lands(tree, cfg, NEW)
    _runs(tree, cfg, NEW, *_slow(2, 10))
    assert _cost(tree, cfg) == 100
    _runs(tree, cfg, NEW, *_slow(1, 10))
    assert _cost(tree, cfg) == 10


def test_a_file_that_goes_back_keeps_the_figure_before_its_first_run_too(tree, cfg):
    _lands(tree, cfg, NEW)
    _runs(tree, cfg, NEW, *_slow(3, 90))
    _runs(tree, cfg, OLD, *_slow(5, 10))
    _lands(tree, cfg, OLD)
    assert _cost(tree, cfg) == 90
    _runs(tree, cfg, OLD, *_slow(2, 10))
    assert _cost(tree, cfg) == 90


def test_no_history_puts_the_cost_under_the_old_rule_without_three_runs_to_show_for_it(tree, cfg):
    """Random histories: files land and go back, the product slows, runs are throttled, name
    another version or none. ``since`` counts independently of the store."""
    rnd = random.Random(20261228)
    texts = [f"{OLD}{n}" for n in range(3)]
    for _ in range(60):
        DU.path(tree).unlink(missing_ok=True)
        landed, since, everyone, stood = rnd.choice(texts), [], [], 0.0
        _lands(tree, cfg, landed)
        for _ in range(12):
            if rnd.random() < 0.2 and (now := rnd.choice(texts)) != landed:
                landed, since = now, []
                _lands(tree, cfg, landed)
            text = rnd.choice([landed, landed, None, *texts])
            seconds, share = rnd.choice([5, 10, 40, 90]), rnd.choice([0.0, 0.0, 0.9])
            row = _runs(tree, cfg, text, (seconds, share))
            everyone.append((seconds, share))
            if share == 0.0 and text in (landed, None):
                since.append(seconds)
            before = statistics.median(DU.usable(row, cfg.ci.guard_throttled_from).seconds)
            cost = _cost(tree, cfg)
            if len(since) < 3:
                assert cost >= max(before, stood), (everyone, since)
            else:
                assert cost == statistics.median(since[-5:]), (everyone, since)
            if any(share == 0.0 for _, share in everyone):
                stood = cost  # throttled runs alone are no figure to hold on to


def test_a_malformed_record_of_the_landed_version_is_dropped_and_the_row_stays(tree, cfg):
    row = _runs(tree, cfg, OLD, (10, 0.0))
    assert DU._clean_rows({GUARD: row})[GUARD] == row
    for bad in (5, {}, {"s": [1]}, {"of": 7, "s": [1]}, {"of": "x", "s": ["1"]}):
        got = DU._clean_rows({GUARD: {**row, "landed": bad}})[GUARD]
        assert "landed" not in got and got["s"] == row["s"]
    odd = {**row, "landed": {**row["landed"], "held": "9"}}
    assert "held" not in DU._clean_rows({GUARD: odd})[GUARD]["landed"]


# -- which version a run timed ------------------------------------------------------------------


def _git_tree(at: Path, text: str) -> Path:
    (at / "tests").mkdir(parents=True)
    (at / GUARD).write_text(text)
    for words in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", "-C", str(at), *words], check=True)
    return at


def test_a_run_names_the_files_of_the_tree_it_tested_not_of_the_project(tree, cfg, tmp_path):
    """`ci` tests a scratch merge that is gone when the times are folded in."""
    scratch = _git_tree(tmp_path / "scratch", NEW)
    with DU.capturing(tree, cfg, gate="ci"):
        env = DU.stage_env(scratch)
        report = shlex.split(env["PYTEST_ADDOPTS"])[-1].split("=", 1)[1]
        Path(report).write_text(
            '<testsuite><testcase classname="tests.test_g" name="test_a" time="9"/></testsuite>'
        )
        (scratch / GUARD).unlink()
    assert DU.load(tree)["files"][GUARD]["s"] == [9]
    assert DU.load(tree)["files"][GUARD]["landed"]["s"] == [], "a run of another version"


def _hand_over(project: Path, lane: Path, tmp_path: Path, monkeypatch, versions) -> str:
    left = tmp_path / "left.json"
    doc = {"schema": DH.SCHEMA, "throttled": 0.0, "versions": versions}
    left.write_text(json.dumps(doc | {"cases": [[GUARD, "tests.test_g.test_a", 1.5]]}))
    monkeypatch.setattr(DH.W, "repo_root", lambda _cwd: project)
    return DH.collect(
        left, lane, Config(), elapsed_s=60.0, record=DU.record_cases, version=DU.version_at
    )


@pytest.mark.parametrize(("said", "kept"), [(OLD, True), (NEW, True), ("else", False)])
def test_a_branch_can_only_name_a_version_that_is_there(tmp_path, monkeypatch, said, kept):
    project, lane = _git_tree(tmp_path / "p", OLD), _git_tree(tmp_path / "l", NEW)
    told = _hand_over(project, lane, tmp_path, monkeypatch, {GUARD: _version(said)})
    assert told.startswith("recorded")
    assert ("no version" in told) is not kept
    row = DU.load(project)["files"][GUARD]
    assert row["s"] == [1.5] and row["landed"]["of"] == _version(OLD)
    # a run of another version is none of the project's; one that names nothing real counts
    assert row["landed"]["s"] == ([] if said == NEW else [1.5])


@pytest.mark.parametrize("versions", [[], {GUARD: 7}, None])
def test_versions_that_are_none_refuse_the_whole_file(tmp_path, monkeypatch, versions):
    project = _git_tree(tmp_path / "p", OLD)
    told = _hand_over(project, project, tmp_path, monkeypatch, versions)
    assert told.startswith("not recorded") and not DU.path(project).exists()
