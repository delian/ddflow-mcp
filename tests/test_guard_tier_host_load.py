"""The guard tier's cost does not depend on how busy the host was (B769cac51b6).

When all lanes together hit the CPU quota of their cgroup, the same guard took up to 3.6 times as
long (101 timings, 2026-12-25: every one over 1.25 times the usual was throttled, none of the 78
others was). The median of such samples turned main red with no guard any dearer. A run records its
throttled share now, and the budget is judged by the unthrottled samples.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _cli_helpers import run_cli

from ddflow.config import Config
from ddflow.infra import hostprobe as HP
from ddflow.services import durations as DU
from ddflow.services.approvals.config_free import is_free
from ddflow.services.ci import guards as GD
from ddflow.services.perf.testtimes import TestCase

GUARD = "tests/test_g.py"


@pytest.fixture
def cfg() -> Config:
    cfg = Config()
    cfg.ci.guard_budget_s = 100
    cfg.ci.always_tests = [GUARD]
    return cfg


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    (tmp_path / "tests").mkdir()
    (tmp_path / GUARD).write_text("ALWAYS = True\n\n\ndef test_a():\n    pass\n")
    return tmp_path


def _runs(tree: Path, cfg: Config, *runs: tuple[float, float | None]) -> dict:
    """Record runs of the guard, each ``(seconds, throttled share)``: the guard's stored row."""
    for seconds, share in runs:
        case = TestCase("tests.test_g.test_a", GUARD, seconds)
        assert DU.record_cases(tree, [case], cfg=cfg, throttled=share)["status"] == "recorded"
    return DU.load(tree)["files"][GUARD]


def _tier(tree: Path, cfg: Config) -> GD.Tier:
    return GD.tier(cfg, tree, tree_files=[])


def _cost(tree: Path, cfg: Config) -> float:
    (guard,) = [g for g in _tier(tree, cfg).guards if g.path == GUARD]
    assert guard.seconds is not None
    return guard.seconds


def test_throttled_samples_do_not_raise_the_cost(tree, cfg):
    _runs(tree, cfg, (20, 0.0), (66, 1.0), (72, 0.9), (55, 0.4))
    got = _tier(tree, cfg)
    assert _cost(tree, cfg) == 20 and got.serial_s == 20
    text = "\n".join(GD.listing(got))
    assert "3 throttled sample(s) of 1 guard(s) left out" in text, text
    assert got.evidence()["throttled_left_out"] == 3


def test_a_guard_that_really_got_slower_goes_over_the_budget(tree, cfg):
    _runs(tree, cfg, (60, 0.0), (61, 0.0), (300, 1.0), (60, 0.0))
    assert _cost(tree, cfg) == 60
    _runs(tree, cfg, (130, 0.0), (131, 0.0), (400, 1.0), (129, 0.0))
    got = _tier(tree, cfg)
    assert not [g for g in got.guards if g.path == GUARD], "over the whole budget by itself"
    assert any(p == GUARD and "over the tier budget" in why for p, why in got.left_out)


def test_the_tier_as_a_whole_still_goes_over_when_its_guards_get_slower(tree, cfg):
    other = "tests/test_h.py"
    (tree / other).write_text("ALWAYS = True\n")
    cfg.ci.always_tests = [GUARD, other]
    for seconds in (70.0, 71.0, 72.0):
        cases = [TestCase("tests.test_g.test_a", GUARD, seconds), TestCase("t.b", other, seconds)]
        DU.record_cases(tree, cases, cfg=cfg, throttled=0.0)
    got = _tier(tree, cfg)
    assert got.serial_s > got.budget_s
    assert "move the dearest" in "\n".join(GD.listing(got))


def test_a_guard_with_only_throttled_samples_still_counts_and_is_named(tree, cfg):
    _runs(tree, cfg, (66, 1.0), (72, 0.9), (70, 0.4))
    got = _tier(tree, cfg)
    assert _cost(tree, cfg) == 70 and not got.unmeasured
    text = "\n".join(GD.listing(got))
    assert f"only throttled samples (1), counted as they are: {GUARD}" in text, text
    assert "left out as" not in text and got.evidence()["only_throttled"] == [GUARD]


def test_a_busy_day_does_not_push_out_the_good_samples_and_all_left_out_are_counted(tree, cfg):
    cfg.suites.durations_keep = 3
    row = _runs(tree, cfg, (20, 0.0), (21, 0.0), *[(60.0 + i, 0.8) for i in range(7)])
    assert len(row["s"]) == 3 and row["s"][:2] == [20, 21]
    assert _cost(tree, cfg) == 21, "the dearer one, while there are fewer than three"
    assert _tier(tree, cfg).evidence()["throttled_left_out"] == 7
    _runs(tree, cfg, (30, 0.0), (31, 0.0), (32, 0.0))
    assert _cost(tree, cfg) == 31, "newer unthrottled samples replace the older ones"


def test_samples_without_a_mark_count_until_there_is_an_unthrottled_one(tree, cfg):
    """A host without a quota, and the samples from before the share was recorded."""
    _runs(tree, cfg, (40, None), (44, None))
    assert _cost(tree, cfg) == 44
    assert "throttled" not in "\n".join(GD.listing(_tier(tree, cfg)))
    _runs(tree, cfg, (90, 0.8))
    got = _tier(tree, cfg)
    assert _cost(tree, cfg) == 44 and got.evidence()["throttled_left_out"] == 1
    _runs(tree, cfg, (20, 0.0))
    got = _tier(tree, cfg)
    assert _cost(tree, cfg) == 44, "one run brings nothing down"
    assert got.evidence()["unmarked_left_out"] == 2
    assert "2 older sample(s) left out" in "\n".join(GD.listing(got))
    _runs(tree, cfg, (20, 0.0), (22, 0.0))
    assert _cost(tree, cfg) == 20


def test_a_row_whose_marks_do_not_fit_is_read_as_unmarked(tree, cfg):
    """An older ddflow that appends a sample leaves no mark for it."""
    row = _runs(tree, cfg, (20, 0.0), (60, 0.9))
    del row["landed"]
    row["s"].append(50)
    assert DU._clean_rows({GUARD: row})[GUARD] == {"s": [20, 60, 50], "at": row["at"]}


def _host(
    root: Path, periods: int, throttled: int, *, quota: str = "12800000 100000"
) -> HP.HostProbe:
    level = root / "cg" / "lanes"
    level.mkdir(parents=True, exist_ok=True)
    (root / "proc" / "self").mkdir(parents=True, exist_ok=True)
    (root / "proc" / "self" / "cgroup").write_text("0::/lanes\n")
    (level / "cpu.max").write_text(quota + "\n")
    (level / "cpu.stat").write_text(
        f"usage_usec 1\nnr_periods {periods}\nnr_throttled {throttled}\nthrottled_usec 9\n"
    )
    return HP.HostProbe(proc=root / "proc", cgroup=root / "cg")


def test_the_share_is_of_the_time_between_two_reads(tmp_path):
    before = _host(tmp_path, 1000, 900).throttle_counts()
    after = _host(tmp_path, 1200, 950).throttle_counts()
    assert HP.throttled_share(before, after) == 0.25


def test_without_a_quota_or_time_there_is_no_share(tmp_path):
    none = _host(tmp_path, 0, 0, quota="max 100000").throttle_counts()
    assert none == {} and HP.throttled_share(none, none) is None
    same = _host(tmp_path, 10, 5).throttle_counts()
    assert HP.throttled_share(same, same) is None
    assert HP.HostProbe(proc=tmp_path / "no", cgroup=tmp_path / "no").throttle_counts() == {}


def test_a_run_records_the_share_of_its_own_time(tree, cfg, tmp_path, monkeypatch):
    counts = iter([{"lanes": (1000, 900)}, {"lanes": (1100, 940)}])
    monkeypatch.setattr(DU, "_throttle_counts", lambda: next(counts))
    with DU.capturing(tree, cfg, gate="ci") as cap:
        assert cap is not None
        env = DU.stage_env()
        assert "--junitxml" in env["PYTEST_ADDOPTS"]
        cap.reports[0].write_text(
            '<testsuite><testcase classname="tests.test_g" name="test_a" time="9"/></testsuite>'
        )
        DU.stage_env()  # a later stage does not start the clock again
    assert DU.load(tree)["files"][GUARD]["t"] == [0.4]


def test_the_cut_off_is_a_setting_and_nought_counts_every_run(tree, cfg):
    _runs(tree, cfg, (20, 0.01), (60, 0.5), (22, 0.01))
    assert _tier(tree, cfg).only_throttled == [GUARD]
    cfg.ci.guard_throttled_from = 0.02
    assert _cost(tree, cfg) == 22
    cfg.ci.guard_throttled_from = 0.0
    assert _cost(tree, cfg) == 22 and not _tier(tree, cfg).throttled


def test_only_a_person_may_change_the_cut_off(repo):
    run_cli(repo, "init")
    assert not is_free("ci.guard_throttled_from")
    code, out, err = run_cli(repo, "config", "ci.guard_throttled_from", "0.5", agent="bot")
    assert code == 3, out + err
    assert Config.load(repo).ci.guard_throttled_from == 0.005
