"""The deferred whole-suite run (CI-main-deferred-full, D-deferred-full-suite-2026-12-01).

Merges stay fast; the whole suite runs once for all the merges awaiting it, at the first idle
moment or at the latest `full_suite_max_wait_s` after the first one. It goes through the
`TestRunner` port, so none of this assumes pytest: the tests drive it with `FakeTestRunner` and a
declared (non-Python) runner, with the run and the member search injected.
"""

from __future__ import annotations

import pytest

from ddflow.adapters.fakes.test_runner import FakeTestRunner
from ddflow.services import deferred as D
from ddflow.services.ci.member_probe import Culprit

HEAD = "h" * 40


def _reqs(*items: str) -> list[D.Request]:
    return [D.Request(item=i, sha=f"{n:040d}", at=1000.0 + n) for n, i in enumerate(items)]


def _run(outcome: str, output: str = "", **ev):
    return lambda command, env: (outcome, {"exit": 0 if outcome == "passed" else 1, **ev}, output)


def _verdict(reqs, execute, search=None, runner=None, command="fake-test"):
    return D.run_full(
        command=command,
        env={},
        requests=reqs,
        runner=runner if runner is not None else FakeTestRunner(),
        execute=execute,
        search=search or (lambda failing: Culprit("unavailable", "no search", suspects=())),
    )


# --- when a run is due -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("now", "last", "idle", "due"),
    [
        (10_000, 0, True, True),  # idle and the interval has passed
        (10_000, 9_000, True, False),  # idle, but one ran a moment ago
        (10_000, 9_000, False, False),
        (10_000, 0, False, False),  # busy slot: wait
    ],
)
def test_a_run_is_due_when_idle_and_the_interval_has_passed(now, last, idle, due):
    got, why = D.due(
        now=now,
        requests=_reqs("a"),
        last_start=last,
        interval_s=4_000,
        max_wait_s=86_400,
        idle=idle,
    )
    assert got is due, why


def test_the_max_wait_forces_a_run_even_when_busy_or_just_run():
    got, _ = D.due(
        now=1000.0 + 90_000, requests=_reqs("a"), last_start=1000.0 + 89_000, interval_s=14_400,
        max_wait_s=86_400, idle=False,
    )  # fmt: skip
    assert got is True


def test_nothing_is_due_without_a_request_or_with_the_knob_off():
    assert not D.due(now=1e9, requests=[], last_start=0, interval_s=1, max_wait_s=1, idle=True)[0]
    assert not D.due(
        now=1e9, requests=_reqs("a"), last_start=0, interval_s=0, max_wait_s=1, idle=True
    )[0]


def test_an_unavailable_run_retries_after_a_quarter_interval():
    kw = {"requests": _reqs("a"), "interval_s": 4_000, "max_wait_s": 86_400, "idle": True}
    assert not D.due(now=10_500, last_start=0, last_unavailable=10_000, **kw)[0]
    assert D.due(now=11_100, last_start=0, last_unavailable=10_000, **kw)[0]


# --- what a run covers -------------------------------------------------------------------


def test_a_run_covers_the_merges_that_are_ancestors_of_the_tested_head():
    reqs = _reqs("a", "b", "c")
    got = D.covered(reqs, lambda sha: sha != reqs[2].sha)
    assert [r.item for r in got] == ["a", "b"]  # c landed after the tested head


# --- one run for many merges -------------------------------------------------------------


def test_two_merges_give_one_run_covering_both():
    calls = []

    def execute(command, env):
        calls.append(command)
        return "passed", {"exit": 0}, "3 passed"

    got = _verdict(_reqs("a", "b"), execute)
    assert len(calls) == 1
    assert got.state == "passed"
    assert got.items == {"a": "passed", "b": "passed"}


def test_the_run_does_not_stop_at_the_first_failure_by_the_adapters_capability():
    seen = []

    def execute(command, env):
        seen.append(command)
        return "passed", {"exit": 0}, "1 passed"

    _verdict(_reqs("a"), execute, command="fake-test --fail-fast")
    assert seen == ["fake-test --no-fail-fast"]  # the adapter lifted it, no pytest flag


def test_a_runner_that_cannot_lift_the_stop_leaves_a_failed_run_awaiting():
    class Stubborn(FakeTestRunner):
        def lift_fail_fast(self, command, env):
            return None

    got = _verdict(
        _reqs("a", "b"),
        _run("failed", "FAILED t1\n"),
        runner=Stubborn(),
        command="fake-test --fail-fast",
    )
    assert got.state == "unavailable"
    assert got.items == {"a": "awaiting", "b": "awaiting"}


# --- failures ----------------------------------------------------------------------------


def test_a_failure_marks_the_suite_red_and_names_the_merges_when_it_cannot_attribute_it():
    got = _verdict(_reqs("a", "b"), _run("failed", "FAILED t1\n2 passed\n"))
    assert got.state == "failed"
    assert got.failing == ("t1",)
    assert got.items == {"a": "awaiting", "b": "awaiting"}  # undetermined: nobody is passed
    assert set(got.suspects) == {"a", "b"}


def test_three_covered_items_the_second_breaks_a_test_only_it_is_failed():
    def search(failing):
        assert failing == ["t1"]
        return Culprit("found", "1 of 3", culprits=("b",), cleared=("a", "c"), failing=("t1",))

    got = _verdict(_reqs("a", "b", "c"), _run("failed", "FAILED t1\n"), search=search)
    assert got.state == "failed"
    assert got.items == {"a": "passed", "b": "failed", "c": "passed"}
    assert got.culprits == ("b",)


def test_an_unbuildable_or_flaky_probe_leaves_all_awaiting_and_names_all_suspects():
    def search(failing):
        return Culprit("flaky", "the probe passed and failed", suspects=("a", "b", "c"))

    got = _verdict(_reqs("a", "b", "c"), _run("failed", "FAILED t1\n"), search=search)
    assert got.items == {"a": "awaiting", "b": "awaiting", "c": "awaiting"}
    assert set(got.suspects) == {"a", "b", "c"}
    assert "flaky" in got.why


def test_a_runner_that_cannot_narrow_by_id_never_clears_a_covered_item():
    class Wide(FakeTestRunner):
        caps = FakeTestRunner.caps.__class__(
            can_narrow_by_id=False, can_list_ids=False, can_lift_fail_fast=True,
            reports_per_test=True,
        )  # fmt: skip

    got = _verdict(
        _reqs("a", "b"),
        _run("failed", "FAILED t1\n"),
        search=lambda failing: pytest.fail("the search must not run"),
        runner=Wide(),
    )
    assert got.items == {"a": "awaiting", "b": "awaiting"}
    assert "narrow" in got.why


def test_a_failure_the_runner_cannot_name_is_not_attributed():
    got = _verdict(_reqs("a"), _run("failed", "boom\n"))
    assert got.state == "unavailable" and got.items == {"a": "awaiting"}


# --- unavailable -------------------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["unavailable", "partial", "timeout"])
def test_an_unavailable_run_leaves_main_unknown_and_the_requests_pending(outcome):
    got = _verdict(_reqs("a", "b"), _run(outcome, "partial output"))
    assert got.state == "unavailable"
    assert got.items == {"a": "awaiting", "b": "awaiting"}


def test_a_pass_that_ran_no_test_is_no_pass():
    got = _verdict(_reqs("a"), _run("passed", "0 passed in 0.1s"))
    assert got.state == "unavailable" and got.items == {"a": "awaiting"}


def test_a_command_no_runner_reads_is_unavailable_never_run():
    ran = []
    got = D.run_full(
        command="make check",
        env={},
        requests=_reqs("a"),
        runner=None,
        execute=lambda c, e: ran.append(c) or ("passed", {}, "ok"),
        search=lambda failing: pytest.fail("no search"),
    )
    assert got.state == "unavailable" and ran == [] and got.items == {"a": "awaiting"}


# --- bugs --------------------------------------------------------------------------------


def test_one_bug_per_failing_test_file_naming_the_suspects_capped():
    runner = type("R", (FakeTestRunner,), {"file_of": staticmethod(lambda i: i.split("::")[0])})()
    got = D.bug_plans(
        ["a/t.go::T1", "a/t.go::T2", "b/u.go::T3", "c/v.go::T4"],
        runner,
        suspects=("m1", "m2"),
        cap=2,
    )
    assert [p.file for p in got] == ["a/t.go", "b/u.go"]  # capped, one per file
    # the cap left c/v.go out: the first bug names its failure too
    assert got[0].ids == ("a/t.go::T1", "a/t.go::T2", "c/v.go::T4")
    assert "+1 failure(s) in 1 more file(s)" in got[0].title
    assert got[0].suspects == ("m1", "m2")
    assert "m1" in got[0].title and "a/t.go" in got[0].title


# --- the store ---------------------------------------------------------------------------


def test_requests_are_remembered_once_per_item_and_cleared_when_settled(tmp_path):
    store = D.Store(tmp_path / "deferred.json")
    store.add(D.Request("a", "1" * 40, 1.0))
    store.add(D.Request("a", "1" * 40, 2.0))  # the same merge: one request
    store.add(D.Request("b", "2" * 40, 3.0))
    assert [r.item for r in store.requests()] == ["a", "b"]
    store.settle([D.Request("a", "1" * 40, 0.0)])
    assert [r.item for r in store.requests()] == ["b"]
    store.note_start(50.0)
    assert D.Store(tmp_path / "deferred.json").last_start() == 50.0  # survives a new process


def test_a_damaged_store_reads_as_empty_never_as_a_crash(tmp_path):
    path = tmp_path / "deferred.json"
    path.write_text("{ not json", "utf-8")
    store = D.Store(path)
    assert store.requests() == [] and store.last_start() == 0.0


# --- a non-Python stack ------------------------------------------------------------------


def test_a_go_suite_runs_through_the_same_service():
    from ddflow.services.testrunner.declared import PRESETS, DeclaredRunner

    runner = DeclaredRunner(PRESETS["go"])
    out = '{"Action":"fail","Package":"p","Test":"TestA"}\n{"Action":"pass","Package":"q","Test":"TestB"}\n'
    got = D.run_full(
        command="go test -json ./...",
        env={},
        requests=_reqs("a", "b"),
        runner=runner,
        execute=lambda c, e: ("failed", {"exit": 1}, out),
        search=lambda failing: Culprit(
            "found", "1 of 2", culprits=("b",), cleared=("a",), failing=tuple(failing)
        ),
    )
    assert got.failing == ("TestA",)
    assert got.items == {"a": "passed", "b": "failed"}


# --- one tick ----------------------------------------------------------------------------


def _tick(tmp_path, reqs, execute, *, idle=True, now=100_000.0, search=None, **kw):
    from ddflow.services.ci import deferred_run as DR

    store = D.Store(tmp_path / "d.json")
    for r in reqs:  # requests made a minute before `now`: the max wait is not what is tested
        store.add(D.Request(r.item, r.sha, now - 60 + r.at - 1000.0))
    recorded, bugs = [], []
    got = DR.tick(
        now=now,
        store=store,
        interval_s=14_400,
        max_wait_s=86_400,
        idle=idle,
        command="fake-test",
        env={},
        runner=FakeTestRunner(),
        is_ancestor=kw.pop("is_ancestor", lambda sha: True),
        execute=execute,
        search=search or (lambda failing: Culprit("unavailable", "x")),
        record=lambda item, state, v: recorded.append((item, state)),
        file_bug=bugs.append,
        **kw,
    )
    return got, store, recorded, bugs


def test_a_due_tick_runs_once_settles_the_store_and_records_each_item(tmp_path):
    ran = []

    def execute(command, env):
        ran.append(command)
        return "passed", {"exit": 0}, "5 passed"

    got, store, recorded, bugs = _tick(tmp_path, _reqs("a", "b"), execute)
    assert got.ran and len(ran) == 1 and got.covered == ("a", "b")
    assert recorded == [("a", "passed"), ("b", "passed")]
    assert store.requests() == [] and bugs == []


def test_a_busy_slot_or_a_recent_run_makes_the_tick_decide_only(tmp_path):
    never = lambda c, e: pytest.fail("must not run")  # noqa: E731
    got, store, recorded, _ = _tick(tmp_path, _reqs("a"), never, idle=False)
    assert not got.ran and recorded == [] and len(store.requests()) == 1


def test_an_unavailable_run_keeps_the_requests_and_delays_the_retry(tmp_path):
    got, store, recorded, _ = _tick(tmp_path, _reqs("a"), _run("unavailable", "x"))
    assert got.ran and got.verdict.state == "unavailable" and recorded == []
    assert len(store.requests()) == 1 and store.last_unavailable() == 100_000.0
    again, *_ = _tick(tmp_path, [], _run("passed", "1 passed"), now=100_500.0)
    assert not again.ran  # a quarter of the interval has not passed


def test_a_failed_attribution_files_one_bug_per_file_naming_the_culprit(tmp_path):
    def search(failing):
        return Culprit("found", "1 of 2", culprits=("b",), cleared=("a",), failing=tuple(failing))

    _got, store, recorded, bugs = _tick(
        tmp_path, _reqs("a", "b"), _run("failed", "FAILED t1\n"), search=search
    )
    assert recorded == [("a", "passed"), ("b", "failed")]
    assert [b.suspects for b in bugs] == [("b",)] and store.requests() == []


def test_an_undetermined_failure_leaves_the_items_pending_and_files_the_bug(tmp_path):
    _got, store, recorded, bugs = _tick(tmp_path, _reqs("a", "b"), _run("failed", "FAILED t1\n"))
    assert [i for i, _ in recorded] == ["a", "b"] and {s for _, s in recorded} == {"awaiting"}
    assert [r.item for r in store.requests()] == ["a", "b"]  # still awaiting
    assert set(bugs[0].suspects) == {"a", "b"}


def test_only_the_merges_in_the_tested_heads_history_are_covered(tmp_path):
    reqs = _reqs("a", "b")
    got, store, *_ = _tick(
        tmp_path, reqs, _run("passed", "1 passed"), is_ancestor=lambda sha: sha == reqs[0].sha
    )
    assert got.covered == ("a",) and [r.item for r in store.requests()] == ["b"]


def test_the_status_line_says_unknown_while_a_run_is_pending():
    from ddflow.services.ci import deferred_run as DR

    assert DR.awaiting_line([], now=0, max_wait_s=10) == ""
    line = DR.awaiting_line(_reqs("a", "b"), now=1000.0, max_wait_s=86_400)
    assert line.startswith("unknown, full run pending (2 merge(s)")


# --- the api over a real repository (a shell suite: nothing here is Python) ----------------


def _suite_repo(repo, body: str):
    import subprocess

    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[gate.unit_tests]\ncommand = "sh suite.sh"\n\n'
        '[test_runner]\nkind = "custom"\nmatch = \'suite\\.sh\'\nresult_format = "tap"\n'
        'narrow_command = "{command} {ids}"\nunlimited_failures = "--all"\n\n'
        "[ci]\nfull_suite_interval_s = 60\n",
        "utf-8",
    )
    (repo / "suite.sh").write_text(body, "utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "suite"], check=True)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


def test_the_api_runs_a_shell_suite_once_for_the_pending_merge(repo):
    from ddflow.api import cirun

    sha = _suite_repo(repo, "echo 'ok 1 - a'\necho 'ok 2 - b'\n")
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(D.Request("T1", sha, 1.0))
    out = cirun.deferred(repo, run=True)
    assert out.data["ran"] and out.data["state"] == "passed", out.data
    assert out.data["covered"] == ["T1"]
    assert D.Store(repo / ".ddflow" / "local" / "deferred.json").requests() == []


def test_the_api_with_nothing_pending_only_reports(repo):
    from ddflow.api import cirun

    _suite_repo(repo, "echo 'ok 1 - a'\n")
    out = cirun.deferred(repo)
    assert out.data["ran"] is False and out.data["pending"] == []


def test_the_api_names_a_failing_test_of_a_shell_suite(repo):
    from ddflow.api import cirun

    sha = _suite_repo(repo, "echo 'ok 1 - a'\necho 'not ok 2 - broken'\nexit 1\n")
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(D.Request("T1", sha, 1.0))
    out = cirun.deferred(repo, run=True)
    assert out.data["ran"] and out.data["state"] == "failed", out.data
    assert out.exit == 1  # a failed suite is not exit 0


# --- review fixes --------------------------------------------------------------------------


def test_the_unavailable_backoff_holds_even_when_the_max_wait_has_passed():
    kw = {"requests": _reqs("a"), "interval_s": 14_400, "max_wait_s": 86_400, "idle": True}
    # the request is overdue, but the run was unavailable a moment ago
    got, why = D.due(now=90_000, last_start=0, last_unavailable=89_900, **kw)
    assert got is False and "unavailable" in why
    assert D.due(now=89_900 + 3_700, last_start=0, last_unavailable=89_900, **kw)[0]


def test_an_unavailable_run_does_not_use_up_the_interval(tmp_path):
    got, store, *_ = _tick(tmp_path, _reqs("a"), _run("unavailable", "x"), now=100_000.0)
    assert got.ran and store.last_start() == 0.0 and store.last_unavailable() == 100_000.0
    later, *_ = _tick(tmp_path, [], _run("passed", "1 passed"), now=100_000.0 + 3_700)
    assert later.ran  # a quarter of the interval is enough to retry


def test_a_recent_run_holds_the_next_one_back_even_when_idle(tmp_path):
    store = D.Store(tmp_path / "d.json")
    store.add(D.Request("a", "1" * 40, 99_900.0))
    store.note_start(99_000.0)
    from ddflow.services.ci import deferred_run as DR

    got = DR.tick(
        now=100_000.0, store=store, interval_s=14_400, max_wait_s=86_400, idle=True,
        command="fake-test", env={}, runner=FakeTestRunner(), is_ancestor=lambda s: True,
        execute=lambda c, e: pytest.fail("must not run"), search=lambda f: None,
        record=lambda *a: None, file_bug=lambda p: None,
    )  # fmt: skip
    assert not got.ran and "ago" in got.why


def test_a_damaged_store_is_moved_aside_and_a_later_write_keeps_working(tmp_path):
    path = tmp_path / "d.json"
    path.write_text("{ not json", "utf-8")
    store = D.Store(path)
    store.add(D.Request("a", "1" * 40, 1.0))
    assert [r.item for r in store.requests()] == ["a"]
    assert (tmp_path / "d.json.corrupt").exists()


def test_a_junk_row_in_the_store_does_not_stop_a_settle(tmp_path):
    import json

    path = tmp_path / "d.json"
    path.write_text(
        json.dumps({"requests": [{"item": "m", "sha": "s", "at": 1.0}, "junk"]}), "utf-8"
    )
    D.Store(path).settle([D.Request("m", "s", 0.0)])
    assert D.Store(path).requests() == []


def test_concurrent_adds_lose_no_request(tmp_path):
    import threading

    path = tmp_path / "d.json"
    threads = [
        threading.Thread(target=lambda n=n: D.Store(path).add(D.Request(f"i{n}", f"{n:040d}", n)))
        for n in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(D.Store(path).requests()) == 8


def test_a_merge_leaves_a_request_only_when_a_runner_reads_the_suite(repo):
    from ddflow.config import Config
    from ddflow.services.ci import deferred_run as DR

    _suite_repo(repo, "echo 'ok 1 - a'\n")
    cfg = Config.load(repo)
    assert DR.request_after_merge(repo, cfg, "T1", "a" * 40, 5.0) is True
    assert [r.item for r in DR.store_for(repo).requests()] == ["T1"]
    (repo / ".ddflow" / "config.toml").write_text(
        "[gate.unit_tests]\ncommand = 'make check'\n", "utf-8"
    )
    assert DR.request_after_merge(repo, Config.load(repo), "T2", "b" * 40, 6.0) is False
    (repo / ".ddflow" / "config.toml").write_text("[ci]\nfull_suite_interval_s = 0\n", "utf-8")
    assert DR.request_after_merge(repo, Config.load(repo), "T3", "c" * 40, 7.0) is False


def test_the_status_line_without_a_deadline_says_so():
    from ddflow.services.ci import deferred_run as DR

    assert "no deadline" in DR.awaiting_line(_reqs("a"), now=1e9, max_wait_s=0)


def test_an_unreadable_store_is_not_treated_as_corrupt(tmp_path, monkeypatch):
    from pathlib import Path

    path = tmp_path / "d.json"
    store = D.Store(path)
    store.add(D.Request("a", "1" * 40, 1.0))
    real = Path.read_text

    def broken(self, *a, **k):
        if self.name == "d.json":
            raise OSError("too many open files")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", broken)
    with pytest.raises(OSError):  # not "nothing awaits": the caller says it could not read
        store.requests()
    assert not (tmp_path / "d.json.corrupt").exists()
    monkeypatch.setattr(Path, "read_text", real)
    assert [r.item for r in store.requests()] == ["a"]  # nothing was destroyed


# --- starting the run ----------------------------------------------------------------------


def _cfg(repo):
    from ddflow.config import Config

    return Config.load(repo)


def test_a_due_run_is_started_detached_once(repo):
    import os

    from ddflow.services.ci import deferred_run as DR

    _suite_repo(repo, "echo 'ok 1 - a'\n")
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1.0))
    launched = []

    def spawn(command, cwd, log):
        launched.append(command)
        return os.getpid()  # a live pid: the claim is held

    first = DR.start_if_due(repo, _cfg(repo), now=1e6, idle=True, spawn=spawn)
    assert first.startswith("started") and "ci deferred --run" in launched[0]
    second = DR.start_if_due(repo, _cfg(repo), now=1e6, idle=True, spawn=spawn)
    assert second.startswith("running") and len(launched) == 1  # one run at a time


def test_a_run_that_is_not_due_is_not_started(repo):
    from ddflow.services.ci import deferred_run as DR

    _suite_repo(repo, "echo 'ok 1 - a'\n")
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1e6 - 10))
    got = DR.start_if_due(
        repo, _cfg(repo), now=1e6, idle=False, spawn=lambda *a: pytest.fail("must not start")
    )
    assert got.startswith("not due")


def test_a_merge_tick_requests_then_starts_and_never_raises(repo):
    from ddflow.services.ci import deferred_run as DR

    _suite_repo(repo, "echo 'ok 1 - a'\n")
    said = []
    DR.tick_after_merge(repo, _cfg(repo), "T1", "a" * 40, 1e6, said.append, spawn=lambda *a: 1)
    assert [r.item for r in DR.store_for(repo).requests()] == ["T1"]
    assert said and said[0].startswith("deferred whole-suite run:")


def test_concurrent_ticks_start_the_run_once(repo):
    import threading
    import time

    from ddflow.adapters.proc import current_pid
    from ddflow.services.ci import deferred_run as DR

    _suite_repo(repo, "echo 'ok 1 - a'\n")
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1.0))
    launched = []

    def spawn(command, cwd, log):
        time.sleep(0.2)  # a slow launch: the window a check-then-write race needs
        launched.append(command)
        return current_pid()

    results = []
    threads = [
        threading.Thread(
            target=lambda: results.append(
                DR.start_if_due(repo, _cfg(repo), now=1e6, idle=True, spawn=spawn)
            )
        )
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(launched) == 1, results
    assert sum(r.startswith("started") for r in results) == 1


def test_a_reader_never_moves_a_damaged_store_aside(tmp_path):
    path = tmp_path / "d.json"
    path.write_text("{ not json", "utf-8")
    store = D.Store(path)
    assert store.requests() == [] and store.last_start() == 0.0
    assert path.exists() and not (tmp_path / "d.json.corrupt").exists()  # only a writer repairs
    store.add(D.Request("a", "1" * 40, 1.0))
    assert (tmp_path / "d.json.corrupt").exists()


def test_an_unavailable_suite_exits_two_and_a_passing_one_zero(repo):
    from ddflow.api import cirun

    sha = _suite_repo(repo, "echo 'ok 1 - a'\n")
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(D.Request("T1", sha, 1.0))
    assert cirun.deferred(repo, run=True).exit == 0
    # a suite that prints no test result is a pass that ran nothing: could not tell
    sha = _suite_repo(repo, "echo nothing to see\n")
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(D.Request("T2", sha, 2.0))
    out = cirun.deferred(repo, run=True)
    assert out.data["state"] == "unavailable" and out.exit == 2


# --- GM-deferred-overdue-reruns: an overdue request must not rerun the suite back to back -----


def test_an_overdue_request_waits_a_quarter_interval_after_an_undecided_run_ended():
    kw = {"requests": _reqs("a"), "interval_s": 14_400, "max_wait_s": 86_400, "idle": True}
    # overdue, the last run started 2 h ago but ended 100 s ago, and decided nothing
    got, why = D.due(now=100_000, last_start=92_800, last_end=99_900, **kw)
    assert got is False and "ended" in why
    assert D.due(now=99_900 + 3_700, last_start=92_800, last_end=99_900, **kw)[0]


def test_the_backoff_after_a_run_is_configurable_and_zero_means_a_quarter():
    kw = {"requests": _reqs("a"), "interval_s": 14_400, "max_wait_s": 86_400, "idle": True}
    assert not D.due(now=100_500, last_start=0, last_end=100_000, backoff_s=900, **kw)[0]
    assert D.due(now=100_901, last_start=0, last_end=100_000, backoff_s=900, **kw)[0]
    assert not D.due(now=100_500, last_start=0, last_end=100_000, backoff_s=0, **kw)[0]


def test_a_failed_undecided_run_notes_its_end_and_the_next_tick_does_not_rerun(tmp_path):
    ends = iter([107_200.0])  # the suite took two hours
    undecided = _run("failed", "FAILED t.py::test_x - boom")
    got, store, recorded, _ = _tick(tmp_path, _reqs("a"), undecided, clock=lambda: next(ends))
    assert got.ran and got.verdict.state == "failed" and recorded == [("a", "awaiting")]
    assert len(store.requests()) == 1 and store.last_end() == 107_200.0
    never = lambda c, e: pytest.fail("must not run")  # noqa: E731
    again, *_ = _tick(tmp_path, [], never, now=107_300.0)
    assert not again.ran  # inside a quarter of the interval after the run ended
