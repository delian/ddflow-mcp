"""The guard budget is judged by timings of the test files as they are now (Bfin0durmix).

The store has the runs of every branch on the machine. After a guard was made cheaper the branches
without the change went on adding slow samples, and main stayed red; old fast ones could as well
hide a guard that got slower. A sample names the version of the file it timed. None of the ways to
use that to hide a real slowdown may work: each has a test here.
"""

from __future__ import annotations

import json
import shlex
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


def test_other_branches_slow_samples_do_not_keep_a_cheaper_guard_dear(tree, cfg):
    _runs(tree, cfg, OLD, *[(100, 0.0)] * 5)
    (tree / GUARD).write_text(NEW)
    _runs(tree, cfg, NEW, (10, 0.0))
    _runs(tree, cfg, OLD, *[(100, 0.0)] * 9)
    assert _cost(tree, cfg) == 10, "nor do they push its samples out"
    assert not _tier(tree, cfg).older
    _runs(tree, cfg, NEW, (12, 0.0), (14, 0.0))
    _runs(tree, cfg, OLD, *[(100, 0.0)] * 5)
    assert _cost(tree, cfg) == 12, "with enough runs of its own, their median alone"


def test_a_guard_made_slower_goes_over_after_one_run_whatever_the_others_measured(tree, cfg):
    other = "tests/test_h.py"
    (tree / other).write_text(OLD)
    cfg.ci.always_tests = [GUARD, other]
    DU.record_cases(tree, [TestCase("t.b", other, 50)], cfg=cfg, throttled=0.0)
    _runs(tree, cfg, OLD, *[(10, 0.0)] * 5)
    assert _tier(tree, cfg).serial_s == 60
    (tree / GUARD).write_text(NEW)
    _runs(tree, cfg, NEW, (190, 0.0))
    _runs(tree, cfg, OLD, *[(10, 0.0)] * 5)
    got = _tier(tree, cfg)
    assert got.serial_s == 240 > got.budget_s
    assert "move the dearest" in "\n".join(GD.listing(got))


def test_an_edit_does_not_clear_the_cost_and_the_listing_says_what_judged_it(tree, cfg):
    _runs(tree, cfg, OLD, *[(100, 0.0)] * 3)
    (tree / GUARD).write_text(NEW)
    got = _tier(tree, cfg)
    assert _cost(tree, cfg) == 100 and got.older == [GUARD] and not got.unmeasured
    assert f"judged by other versions of the file (1), no usable run of this one yet: {GUARD}" in (
        "\n".join(GD.listing(got))
    )
    assert got.evidence()["other_versions"] == 1


def test_until_there_are_enough_runs_the_slowest_counts_then_the_median(tree, cfg):
    _runs(tree, cfg, OLD, (40, 0.0), (9, 0.0))
    assert _cost(tree, cfg) == 40, "one lucky run does not set the cost"
    _runs(tree, cfg, OLD, (10, 0.0))
    assert _cost(tree, cfg) == 10


def test_a_slower_product_shows_in_an_unchanged_test_file(tree, cfg):
    _runs(tree, cfg, OLD, *[(10, 0.0)] * 5)
    _runs(tree, cfg, OLD, *[(90, 0.0)] * 3)
    assert _cost(tree, cfg) == 90


@pytest.mark.parametrize(
    ("throttled", "cost", "older"), [((30, 25), 25, False), ((400, 300), 100, True)]
)
def test_throttled_runs_only_ever_bring_the_cost_down(tree, cfg, throttled, cost, older):
    """The real cost is at most what a throttled run took; more than the old figure says nothing."""
    _runs(tree, cfg, OLD, *[(100, 0.0)] * 5)
    (tree / GUARD).write_text(NEW)
    _runs(tree, cfg, NEW, *[(s, 0.9) for s in throttled])
    assert _cost(tree, cfg) == cost
    assert _tier(tree, cfg).older == ([GUARD] if older else [])
    _runs(tree, cfg, NEW, (150, 0.0))
    assert _cost(tree, cfg) == 150, "an unthrottled run decides over both"


def test_runs_that_name_no_version_count_as_before(tree, cfg):
    _runs(tree, cfg, None, (20, 0.0), (30, 0.0), (40, 0.0))
    assert _cost(tree, cfg) == 30 and _tier(tree, cfg).older == [GUARD]


def test_the_projects_version_and_the_newest_ones_are_kept(tree, cfg):
    cfg.suites.durations_keep = 2
    _runs(tree, cfg, OLD, (10, 0.0))
    for n in range(4):
        row = _runs(tree, cfg, f"{OLD}{n}", (20, 0.0))
    assert set(row["v"]) == {_version(OLD), _version(f"{OLD}2"), _version(f"{OLD}3")}


def test_a_malformed_version_is_dropped_and_the_row_stays(tree, cfg):
    row = _runs(tree, cfg, OLD, (10, 0.0))
    good = row["v"][_version(OLD)]
    bad = {**row, "v": {"x": 5, "y": {"s": ["1"]}, "z": {"s": []}, _version(OLD): good}}
    assert DU._clean_rows({GUARD: bad})[GUARD] == row
    assert "v" not in DU._clean_rows({GUARD: {**row, "v": [1]}})[GUARD]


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
    assert set(DU.load(tree)["files"][GUARD]["v"]) == {_version(NEW)}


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
    assert row["s"] == [1.5] and set(row.get("v", {})) == ({_version(said)} if kept else set())


@pytest.mark.parametrize("versions", [[], {GUARD: 7}, None])
def test_versions_that_are_none_refuse_the_whole_file(tmp_path, monkeypatch, versions):
    project = _git_tree(tmp_path / "p", OLD)
    told = _hand_over(project, project, tmp_path, monkeypatch, versions)
    assert told.startswith("not recorded") and not DU.path(project).exists()
