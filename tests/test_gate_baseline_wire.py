"""ci and unit_tests judge a failure against the base's RECORDED known-red set (GM-baseline-wire).

A branch on an older main is judged against the recorded set of the commit it contains, not
against main's moved tip (B1c1e1c9213); a failing id outside the set is new; an expired entry is
not read; a failure that passes alone on the base is recorded flaky; one detached run records a
sha, once.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.api import gate_baseline as GB
from ddflow.services import baseline_measure as BM
from ddflow.services import baseline_store as BS
from ddflow.services import baseline_wire as BW
from ddflow.services.gates.defs import GateDef

A = "tests/test_x.py::test_a"
B = "tests/test_x.py::test_b"
TEXT = "assert 1 == 2"
CMD = "pytest -q tests/"
GDEF = GateDef(id="unit_tests", command=CMD)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _cfg(
    source: str = "recorded",
    measure: str = "off",
    keep: int = 14,
    max_behind: int = 0,
    single_flight: str = "on",
) -> SimpleNamespace:
    return SimpleNamespace(
        baseline=SimpleNamespace(
            source=source,
            measure=measure,
            keep=keep,
            max_behind=max_behind,
            single_flight=single_flight,
        ),
        gates=SimpleNamespace(
            baseline_cache_ttl_s=0,
            baseline_red_auto="off",
            unit_tests_max_files=100,
            unit_tests_hub_importers=100,
            unit_tests_max_hops=2,
            unit_tests_name_max_tests=30,
        ),
    )


@pytest.fixture
def lagging(repo: Path, tmp_path: Path):
    """main moved on after the branch forked: ``(fork sha, tip sha, the branch's worktree)``."""
    fork = _git(repo, "rev-parse", "HEAD")
    _git(repo, "branch", "feat")
    (repo / "later.txt").write_text("main moved\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "main moves")
    tip = _git(repo, "rev-parse", "HEAD")
    tree = tmp_path / "feat-tree"
    _git(repo, "worktree", "add", "-q", str(tree), "feat")
    return fork, tip, tree


def _never_run(g, where=None):
    raise AssertionError("the base was run: the recorded set should have answered")


def _record(repo: Path, sha: str, failing: dict[str, str], *, now: float | None = None, flaky=()):
    return BS.baseline_for(
        repo,
        sha,
        CMD,
        lambda: BS.Measured(failures=failing, flaky=frozenset(flaky)),
        keep_days=14,
        now=now,
    )


def _compare(repo, cfg, tree, ids, run=_never_run, gate="unit_tests", before=None, tested=""):
    return BW.compare(
        repo,
        cfg,
        gate,
        "main",
        GDEF,
        lambda: GDEF,
        ids,
        run,
        tree,
        before or dict.fromkeys(ids, TEXT),
        tested=tested,
    )


def test_a_branch_on_an_older_base_is_judged_against_that_bases_recorded_set(repo, lagging) -> None:
    fork, tip, tree = lagging
    _record(repo, fork, {A: TEXT})  # main was red on A when the branch forked
    found = _compare(repo, _cfg(), tree, [A])
    assert found["red"] is True and found["recorded"] is True, found
    assert found["base_sha"] == fork != tip


def test_off_keeps_the_comparison_with_the_tip(repo, lagging) -> None:
    fork, _tip, tree = lagging
    _record(repo, fork, {A: TEXT})

    def passes_on_the_tip(g, where=None):
        return "passed", {"exit": 0, "summary": ["1 passed in 0.1s"], "failed_tests": []}

    found = _compare(repo, _cfg(source="off"), tree, [A], run=passes_on_the_tip)
    assert found["red"] is False and "recorded" not in found, found


def test_a_new_failing_id_outside_the_recorded_set_is_not_red(repo, lagging) -> None:
    fork, _tip, tree = lagging
    _record(repo, fork, {A: TEXT})
    found = _compare(repo, _cfg(), tree, [A, B])
    assert found["red"] is False
    assert found["still_failing"] == [A] and found["unmeasured"] == []


def test_a_stale_branch_is_told_the_exact_next_call(repo, lagging) -> None:
    fork, tip, tree = lagging
    _record(repo, fork, {A: TEXT})
    found = _compare(repo, _cfg(), tree, [B])
    assert found["stale"]["behind"] == 1 and found["stale"]["tip"] == tip
    said = BW.stale_text(found, "main")
    assert "`ddflow sync`" in said and "1 commit(s) behind main" in said, said


def test_a_current_branch_is_not_told_it_is_stale(repo) -> None:
    sha = _git(repo, "rev-parse", "HEAD")
    _record(repo, sha, {A: TEXT})
    found = _compare(repo, _cfg(), repo, [B])
    assert "stale" not in found and BW.stale_text(found, "main") == ""


def test_an_expired_entry_is_not_read(repo, lagging) -> None:
    fork, _tip, tree = lagging
    _record(repo, fork, {A: TEXT}, now=1.0)  # measured at the epoch: far past [baseline].keep
    ran: list = []

    def passes(g, where=None):
        ran.append(where)
        return "passed", {"exit": 0, "summary": ["1 passed in 0.1s"], "failed_tests": []}

    found = _compare(repo, _cfg(), tree, [A], run=passes)
    assert ran and found["red"] is False and found["recorded"] is False, found


def test_ci_is_judged_at_the_tip_it_merges_and_unit_tests_at_the_fork(repo, lagging) -> None:
    fork, tip, tree = lagging
    assert BW.base_of("ci", repo, tree, "main")[0] == tip
    assert BW.base_of("unit_tests", repo, tree, "main")[0] == fork


def test_ci_is_judged_at_the_main_commit_its_run_merged_not_the_tip_now(repo, lagging) -> None:
    """B48c70b6773: ci merged main at the fork and ran for a while; main moved on meanwhile. The
    run's tree (`ci_run.tested_sha`) holds the old main commit, so that is the base it is judged
    against: a test main fixed (or broke) since is not the branch's doing."""
    fork, tip, tree = lagging
    assert BW.base_of("ci", repo, tree, "main", tested=fork)[0] == fork
    assert BW.base_of("ci", repo, tree, "main", tested="")[0] == tip  # no run facts: the tip
    assert BW.base_of("ci", repo, tree, "main", tested="0" * 40)[0] == tip  # unknown: the tip
    _record(repo, fork, {A: TEXT})  # main was red on A at the commit the run merged
    found = _compare(repo, _cfg(), tree, [A], gate="ci", tested=fork)
    assert found["red"] is True and found["base_sha"] == fork != tip, found
    new = _compare(
        repo, _cfg(), tree, [B], gate="ci", tested=fork
    )  # a new failure: main moved, said
    assert new["red"] is False and new["stale"]["tip"] == tip and new["stale"]["behind"] == 1


def test_a_text_that_differs_from_the_record_is_settled_on_the_base(repo, lagging) -> None:
    fork, _tip, tree = lagging
    _record(repo, fork, {A: "assert 1 == 2"})
    asked: list = []

    def base_fails_with_the_branchs_text(g, where=None):
        asked.append(g.command)
        return (
            "failed",
            {
                "exit": 1,
                "summary": ["1 failed in 0.1s"],
                "failed_tests": [A],
                "failed_reasons": {A: "assert 1 == 3"},
            },
        )

    found = _compare(
        repo, _cfg(), tree, [A], run=base_fails_with_the_branchs_text, before={A: "assert 1 == 3"}
    )
    assert asked, "a differing digest is settled by running the id on the base"
    assert found["red"] is True and found["different"] == [], found


def test_a_failure_that_passes_alone_is_recorded_flaky_not_baseline_red(repo) -> None:
    sha = _git(repo, "rev-parse", "HEAD")
    runs: list[str] = []

    def run(g, where=None):
        runs.append(g.command)
        if g.command != "pytest -q":  # the failures re-run apart from the whole suite: B passes
            return "failed", {
                "exit": 1,
                "summary": ["1 failed, 1 passed in 0.1s"],
                "failed_tests": [A],
                "failed_reasons": {A: TEXT},
            }
        return "failed", {  # the whole run: both fail under load
            "exit": 1,
            "summary": ["2 failed in 0.1s"],
            "failed_tests": [A, B],
            "failed_reasons": {A: TEXT, B: "timeout"},
        }

    got = BM.measure_on(repo, sha, GateDef(id="unit_tests", command="pytest -q"), run)
    assert set(got.failures) == {A} and got.flaky == {B}, got
    held = BS.baseline_for(repo, sha, "pytest -q", lambda: got, keep_days=14)
    assert held.flaky == (B,) and list(held.failing) == [A]
    found = BW.judge(held, [B], {B: "timeout"})
    assert found["red"] is False and found["base_flaky"] == [B]


def test_one_detached_run_records_a_sha_once(repo, monkeypatch) -> None:
    import os

    sha = _git(repo, "rev-parse", "HEAD")
    launched: list[str] = []

    def launch(command, cwd, log):
        launched.append(command)
        return os.getpid()  # a pid that is alive

    monkeypatch.setattr(BW.jobs, "launch", launch)
    first = BW.start_measure(repo, sha, CMD, 14)
    second = BW.start_measure(repo, sha, CMD, 14)
    assert first["state"] == "started" and second["state"] == "running", (first, second)
    assert len(launched) == 1 and "baseline_measure" in launched[0]
    _record(repo, sha, {})
    assert BW.start_measure(repo, sha, CMD, 14)["state"] == "recorded"


def test_a_miss_starts_the_measure_when_auto_and_never_when_off(repo, lagging, monkeypatch) -> None:
    fork, _tip, tree = lagging
    started: list = []
    monkeypatch.setattr(
        BW, "start_measure", lambda r, s, c, k, **kw: started.append(s) or {"state": "x"}
    )

    def fails(g, where=None):
        return "failed", {"exit": 1, "summary": ["1 failed"], "failed_tests": [A]}

    off = _compare(repo, _cfg(measure="off"), tree, [A], run=fails)
    assert not started and "measure" not in off
    auto = _compare(repo, _cfg(measure="auto"), tree, [A], run=fails)
    assert started == [fork] and auto["measure"] == {"state": "x"}, auto


def test_the_gate_reason_for_a_new_failure_on_a_stale_branch_names_the_sync(
    repo, lagging, monkeypatch
) -> None:
    fork, _tip, tree = lagging
    _record(repo, fork, {A: TEXT})
    monkeypatch.setattr(GB, "_unit_tests_def", lambda r, c: GDEF)
    ev: dict = {"failed_tests": [B], "failed_reasons": {B: TEXT}}
    it = SimpleNamespace(id="T1", base="main")
    outcome, why = GB.apply(
        repo, _cfg(), "worker", it, "unit_tests", GDEF, "failed", ev, _never_run, False, tree
    )
    assert outcome == "failed", why
    assert f"not failing on main ({fork[:8]})" in why and "`ddflow sync`" in why, why


def test_the_knobs_are_declared_with_the_documented_defaults() -> None:
    from ddflow.config import Config

    cfg = Config.load(env={})
    assert (cfg.baseline.source, cfg.baseline.measure) == ("recorded", "off")


def test_the_detached_run_records_the_base_it_is_asked_for(repo) -> None:
    """`python -m ddflow.services.baseline_measure`: the command whole on a scratch checkout of
    the sha, each failure again apart, a complete record stored, the single-flight marker gone."""
    from conftest import run_cli

    run_cli(repo, "init")
    (repo / "bin").mkdir()
    (repo / "tests").mkdir()
    (repo / "tests" / "test_x.py").write_text("def test_a():\n    pass\n")
    script = repo / "bin" / "pytest"
    script.write_text(
        "#!/bin/sh\n"
        "printf '____ test_a ____\\nE assert 1 == 2\\n=== short test summary info ===\\n"
        f"FAILED {A} - assert 1 == 2\\n1 failed in 0.1s\\n'; exit 1\n"
    )
    script.chmod(0o755)
    command = "./bin/pytest -q tests/"
    (repo / ".ddflow" / "gates.toml").write_text(
        f'[gate.unit_tests]\ncommand = "{command}"\ncwd = "repo"\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "project")
    sha = _git(repo, "rev-parse", "HEAD")
    marker = BW.marker(repo, sha, command)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{}")
    assert BM.main([str(repo), sha, command]) == 0
    held = BS.load(repo, sha, command, keep_days=14)
    assert held is not None and held.complete and list(held.failing) == [A], held
    assert not marker.exists()
    assert BM.main([str(repo), sha, "another command"]) == 2


def test_an_id_in_both_failures_and_flaky_is_stored_flaky_only(tmp_path: Path) -> None:
    got = BS.baseline_for(
        tmp_path,
        "c" * 40,
        CMD,
        lambda: BS.Measured(failures={A: TEXT, B: "timeout"}, flaky=frozenset({B})),
        keep_days=14,
    )
    assert list(got.failing) == [A] and got.flaky == (B,)
    again = BS.load(tmp_path, "c" * 40, CMD, keep_days=14)
    assert again is not None and list(again.failing) == [A] and again.flaky == (B,)


def test_concurrent_callers_start_one_run_and_a_dead_claim_is_replaced(repo, monkeypatch) -> None:
    """Starting a run is serialised: two lanes at one sha (even both finding the same dead claim)
    start one run; a claim whose run is gone is replaced; a young claim without a pid is a launch
    in progress."""
    import os
    import threading
    import time

    sha = _git(repo, "rev-parse", "HEAD")
    launched: list[str] = []

    def launch(command, cwd, log):
        launched.append(command)
        time.sleep(0.3)  # long enough for the other caller to arrive mid-launch
        return os.getpid()

    monkeypatch.setattr(BW.jobs, "launch", launch)
    marker = BW.marker(repo, sha, CMD)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text('{"pid": 2147483646}')  # a run that is gone: both callers see it
    got: list[dict] = []
    threads = [
        threading.Thread(target=lambda: got.append(BW.start_measure(repo, sha, CMD, 14)))
        for _ in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(g["state"] for g in got) == ["running", "started"], got
    assert len(launched) == 1
    marker.write_text("{}")  # a claim with no pid yet, just made: a launch is in progress
    assert BW.start_measure(repo, sha, CMD, 14)["state"] == "running" and len(launched) == 1


def test_a_launch_that_fails_leaves_no_claim(repo, monkeypatch) -> None:
    sha = _git(repo, "rev-parse", "HEAD")

    def launch(command, cwd, log):
        raise RuntimeError("no setsid")

    monkeypatch.setattr(BW.jobs, "launch", launch)
    assert BW.start_measure(repo, sha, CMD, 14)["state"] == "failed"
    assert not BW.marker(repo, sha, CMD).exists()


def test_the_detached_run_clears_the_marker_when_it_stops_early(repo) -> None:
    sha = _git(repo, "rev-parse", "HEAD")
    marker = BW.marker(repo, sha, CMD)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{}")
    assert BM.main([str(repo), sha, CMD]) == 2  # no unit_tests gate has this command
    assert not marker.exists()


def test_an_entry_written_before_flaky_was_kept_is_measured_again(tmp_path: Path) -> None:
    sha = "d" * 40
    path = BS._path(tmp_path, sha, CMD)
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"sha": sha, "complete": True, "measured_at": 1e12, "tests": {A: "x"}}),
        encoding="utf-8",
    )
    assert BS.load(tmp_path, sha, CMD, keep_days=10**9, now=1e12) is None


def test_a_caller_that_waited_for_the_lock_finds_what_the_run_recorded(repo, monkeypatch) -> None:
    """The record is read under the lock: a run that finished while a caller waited is not run
    again."""
    sha = _git(repo, "rev-parse", "HEAD")
    launched: list[str] = []
    monkeypatch.setattr(BW.jobs, "launch", lambda c, w, log: launched.append(c) or 1)
    real = BW._exclusive

    import contextlib

    @contextlib.contextmanager
    def waited(path):
        with real(path):
            _record(repo, sha, {A: TEXT})  # the other caller's run recorded it meanwhile
            yield

    monkeypatch.setattr(BW, "_exclusive", waited)
    assert BW.start_measure(repo, sha, CMD, 14)["state"] == "recorded"
    assert not launched


def test_a_recorded_sha_needs_no_lock(repo, monkeypatch) -> None:
    sha = _git(repo, "rev-parse", "HEAD")
    _record(repo, sha, {A: TEXT})

    def never(path):
        raise AssertionError("the lock was asked for although the record exists")

    monkeypatch.setattr(BW, "_exclusive", never)
    assert BW.start_measure(repo, sha, CMD, 14)["state"] == "recorded"


def test_an_unreadable_record_is_not_a_crash_and_is_measured(repo, monkeypatch) -> None:
    sha = _git(repo, "rev-parse", "HEAD")
    BS._path(repo, sha, CMD).mkdir(parents=True)  # reading it raises an OSError
    monkeypatch.setattr(BW.jobs, "launch", lambda c, w, log: 1)
    assert BW.start_measure(repo, sha, CMD, 14)["state"] == "started"


def test_a_record_older_than_keep_is_measured_again_not_called_recorded(repo) -> None:
    sha = _git(repo, "rev-parse", "HEAD")
    _record(repo, sha, {A: TEXT}, now=1.0)  # far older than [baseline].keep
    assert BW._recorded(repo, sha, CMD, 14) is False


def test_a_new_failure_that_is_flaky_on_the_base_says_so(repo, lagging, monkeypatch) -> None:
    fork, _tip, tree = lagging
    _record(repo, fork, {A: TEXT}, flaky=[B])
    monkeypatch.setattr(GB, "_unit_tests_def", lambda r, c: GDEF)
    ev: dict = {"failed_tests": [B], "failed_reasons": {B: "timeout"}}
    it = SimpleNamespace(id="T1", base="main")
    outcome, why = GB.apply(
        repo, _cfg(), "worker", it, "unit_tests", GDEF, "failed", ev, _never_run, False, tree
    )
    assert outcome == "failed" and "recorded flaky" in why and B in why, why


@pytest.fixture
def history(repo: Path):
    """``(shas, tip)``: ``shas[0]`` is the oldest of five commits on main, the tip is HEAD."""
    shas = [_git(repo, "rev-parse", "HEAD")]
    for n in range(4):
        (repo / f"f{n}.txt").write_text(str(n))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", f"c{n}")
        shas.append(_git(repo, "rev-parse", "HEAD"))
    return shas


def test_two_shas_start_one_measurement_not_two(repo, history, monkeypatch) -> None:
    """B2520186988: a measurement alive for one sha holds back the next sha's (single flight)."""
    import os

    launched: list[str] = []
    monkeypatch.setattr(
        BW.jobs, "launch", lambda command, cwd, log: launched.append(command) or os.getpid()
    )
    first = BW.start_measure(repo, history[2], CMD, 14)
    second = BW.start_measure(repo, history[4], CMD, 14)
    assert first["state"] == "started" and second["state"] == "running", (first, second)
    assert len(launched) == 1
    assert second["sha"] == history[2]
    BW.marker(repo, history[2], CMD).write_text('{"pid": 2147483646}')  # that run died
    third = BW.start_measure(repo, history[4], CMD, 14)
    assert third["state"] == "started" and len(launched) == 2, third  # a dead one is cleared
    off = BW.start_measure(repo, history[3], CMD, 14, single=False)
    assert off["state"] == "started" and len(launched) == 3, off  # the knob lifts the limit


def _base_fails(*ids: str, asked: list | None = None):
    """A run on the base in which ``ids`` fail with TEXT and every other test passes."""

    def run(g, where=None):
        if asked is not None:
            asked.append(g.command)
        return "failed" if ids else "passed", {
            "exit": 1 if ids else 0,
            "summary": [f"{len(ids)} failed, 1 passed" if ids else "1 passed"],
            "failed_tests": list(ids),
            "failed_reasons": dict.fromkeys(ids, TEXT),
        }

    return run


def test_a_test_main_fixed_since_the_ancestors_record_is_not_blamed_on_main(repo, history) -> None:
    """Bug B25bb16b885 (operator, Q380f4714d7: rerun those tests on the base commit): red at the
    ancestor, fixed on main since, broken again by the branch with the same text."""
    _record(repo, history[1], {A: TEXT})
    asked: list = []
    got = _compare(repo, _cfg(max_behind=150), repo, [A], run=_base_fails(asked=asked))
    assert len(asked) == 1 and A in asked[0], asked
    assert got["red"] is False and got["still_failing"] == [], got
    assert got["baseline_from"]["behind"] == 3
    assert "ran again" in BW.from_text(got)


def test_a_test_flaky_at_the_ancestor_is_asked_on_the_base_too(repo, history) -> None:
    _record(repo, history[1], {}, flaky=[A])
    red = _compare(repo, _cfg(max_behind=150), repo, [A], run=_base_fails(A))
    assert red["red"] is True and red["base_flaky"] == [], red
    green = _compare(repo, _cfg(max_behind=150), repo, [A], run=_base_fails())
    assert green["red"] is False and green["base_flaky"] == [A], green
    other = _compare(
        repo, _cfg(max_behind=150), repo, [A], run=_base_fails(A), before={A: "assert 5 == 6"}
    )
    assert other["different"] == [A] and other["base_flaky"] == [], other
    blind = _compare(repo, _cfg(max_behind=150), repo, [A], run=_not_measured)
    assert blind["unmeasured"] == [A] and blind["base_flaky"] == [], blind


def _not_measured(g, where=None):
    return "unavailable", {"exit": 2, "summary": ["could not measure"], "failed_tests": []}


def test_an_exact_record_still_answers_without_a_run(repo, history) -> None:
    _record(repo, history[1], {A: TEXT})
    _record(repo, history[4], {A: TEXT})
    assert _compare(repo, _cfg(max_behind=150), repo, [A])["red"] is True


def test_an_ancestors_record_and_a_run_on_the_base_answer_a_sha_with_none(repo, history) -> None:
    ancestor, sha = history[1], history[4]
    _record(repo, ancestor, {A: TEXT})
    got = _compare(repo, _cfg(max_behind=150), repo, [A], run=_base_fails(A))
    assert got["red"] is True and got["recorded"] is True, got
    assert got["base_sha"] == sha
    assert got["baseline_from"] == {"sha": ancestor, "behind": 3}, got

    # red now and green on the base is NEW: it still fails
    new = _compare(repo, _cfg(max_behind=150), repo, [A, B], run=_base_fails(A))
    assert new["red"] is False and new["still_failing"] == [A], new
    assert new["baseline_from"]["behind"] == 3


def test_an_ancestor_missing_a_candidate_is_probed_on_the_exact_sha(repo, history) -> None:
    _record(repo, history[1], {A: TEXT})
    calls: list = []
    got = _compare(repo, _cfg(max_behind=150), repo, [A, B], run=_base_fails(A, B, asked=calls))
    assert len(calls) == 1
    assert got["recorded"] is True
    assert got["base_sha"] == history[4]
    assert got["still_failing"] == [A, B]
    assert got["red"] is True


def test_an_unmeasured_missing_candidate_is_unmeasured_not_new(repo, history) -> None:
    ancestor, sha = history[1], history[4]
    _record(repo, ancestor, {A: TEXT})

    def unavailable(g, where=None):
        return "unavailable", {
            "exit": 2,
            "summary": ["could not measure"],
            "failed_tests": [],
        }

    got = _compare(
        repo,
        _cfg(max_behind=150, measure="off"),
        repo,
        [A, B],
        run=unavailable,
    )
    assert got["base_sha"] == sha
    assert (
        got["unmeasured"] == [A, B] and got["still_failing"] == []
    )  # the record alone blames nobody
    assert "new_failures" not in got


def test_a_candidate_without_failure_text_is_uncompared(repo, history) -> None:
    _record(repo, history[1], {A: TEXT})
    got = _compare(
        repo, _cfg(max_behind=150), repo, [A, B], run=_base_fails(A, B), before={A: TEXT, B: ""}
    )
    assert B in got["uncompared"] and A not in got["uncompared"], got


def test_an_ancestor_beyond_the_cap_or_off_the_branch_is_not_read(repo, history) -> None:
    _record(repo, history[1], {A: TEXT})
    capped = _compare(repo, _cfg(max_behind=2), repo, [A], run=_unmeasured)
    assert capped["recorded"] is False and "baseline_from" not in capped, capped
    off = _compare(repo, _cfg(max_behind=0), repo, [A], run=_unmeasured)
    assert off["recorded"] is False
    # a side branch's record is no ancestor of the tip
    _git(repo, "checkout", "-q", "-b", "side", history[1])
    (repo / "s.txt").write_text("s")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "side")
    side = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _record(repo, side, {A: TEXT})
    BS._path(repo, history[1], CMD).unlink()
    _record(repo, history[1], {A: TEXT}, now=1.0)  # expired
    got = _compare(repo, _cfg(max_behind=150), repo, [A], run=_unmeasured)
    assert got["recorded"] is False, got


def _unmeasured(g, where=None):
    return "failed", {"exit": 1, "summary": ["1 failed"], "failed_tests": [A]}


def test_the_newest_ancestor_record_wins_and_the_exact_sha_wins_over_both(repo, history) -> None:
    _record(repo, history[0], {})
    _record(repo, history[2], {A: TEXT})
    got = _compare(repo, _cfg(max_behind=150), repo, [A], run=_base_fails(A))
    assert got["baseline_from"] == {"sha": history[2], "behind": 2}, got
    _record(repo, history[4], {})
    exact = _compare(repo, _cfg(max_behind=150), repo, [A], run=_unmeasured)
    assert "baseline_from" not in exact and exact["base_sha"] == history[4]


def test_an_obsolete_sha_is_not_measured_and_an_ancestor_answer_starts_nothing(
    repo, history, monkeypatch
) -> None:
    started: list = []
    monkeypatch.setattr(BW, "start_measure", lambda r, s, c, k, **kw: started.append(s) or {})
    cfg = _cfg(measure="auto", max_behind=2)
    tree = repo
    _git(repo, "checkout", "-q", "-b", "feat", history[1])
    out = _compare(repo, cfg, tree, [A], run=_unmeasured)  # unit_tests: fork is 3 behind main
    assert started == [] and out["measure"]["state"] == "obsolete", out
    assert out["measure"]["behind"] == 3
    _git(repo, "checkout", "-q", "main")
    _record(repo, history[3], {A: TEXT})
    got = _compare(repo, _cfg(measure="auto", max_behind=150), repo, [A], run=_base_fails(A))
    assert started == [] and "measure" not in got, got


def test_the_new_knobs_are_declared_with_safe_defaults() -> None:
    from ddflow.config import Config

    cfg = Config.load(env={})
    assert (cfg.baseline.max_behind, cfg.baseline.single_flight) == (150, "on")


def test_a_live_run_of_the_same_sha_under_another_command_also_holds_the_flight(
    repo, history, monkeypatch
) -> None:
    import os

    launched: list[str] = []
    monkeypatch.setattr(
        BW.jobs, "launch", lambda command, cwd, log: launched.append(command) or os.getpid()
    )
    assert BW.start_measure(repo, history[2], "other-cmd", 14)["state"] == "started"
    assert BW.start_measure(repo, history[2], CMD, 14)["state"] == "running"
    assert len(launched) == 1
