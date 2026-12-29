"""An unavailable deferred run says why (tick why, ci output, recorded event), and an overdue
request is retried once the backoff ends (B-deferred-run-unavailable-no-reason-no-retry)."""

from __future__ import annotations

import subprocess
from contextlib import contextmanager
from types import SimpleNamespace as NS

from conftest import run_cli

from ddflow.api import cirun as AR
from ddflow.api import schedule_tick as ST
from ddflow.services import deferred as D
from ddflow.services import jobs
from ddflow.services.ci import deferred_run as DR

OVER = "the temp folder is past [tmp].max_bytes"


def test_the_reason_the_run_gave_reaches_the_tick_why(tmp_path):
    store = D.Store(tmp_path / "d.json")
    store.add(D.Request("T1", "a" * 40, 1.0))
    runner = NS(lift_fail_fast=lambda c, e: None, stops_early=lambda c: False)
    got = DR.tick(
        now=100.0, store=store, interval_s=10, max_wait_s=5, idle=True, command="x", env={},
        runner=runner, is_ancestor=lambda s: True,
        execute=lambda c, e: ("unavailable", {"reason": OVER}, ""),
        search=lambda f: None, record=lambda *a: None, file_bug=lambda p: None,
    )  # fmt: skip
    assert got.ran and OVER in got.why


def _suite_repo(repo):
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        '[gate.unit_tests]\ncommand = "sh suite.sh"\n\n'
        '[test_runner]\nkind = "custom"\nmatch = \'suite\\.sh\'\nresult_format = "tap"\n\n'
        "[ci]\nfull_suite_interval_s = 400\nfull_suite_max_wait_s = 50\n\n"
        '[scheduler]\ntick = "lazy"\ntick_min_interval_s = 0\n',
        "utf-8",
    )
    (repo / "suite.sh").write_text("echo 'ok 1 - a'\n", "utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "suite"], check=True)
    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


def test_ci_deferred_reports_and_records_the_unavailable_reason(repo, monkeypatch):
    sha = _suite_repo(repo)
    DR.store_for(repo).add(D.Request("T1", sha, 1.0))

    @contextmanager
    def no_tree(*a, **k):
        yield None, OVER

    monkeypatch.setattr(AR, "merge_tree", no_tree)
    out = AR.deferred(repo, run=True)
    assert out.exit == 2 and OVER in out.data["why"]
    results = AR._load(repo, "")[2].ci_results
    assert any(r["stage"] == "deferred" and r["status"] == "unavailable" for r in results)
    assert any(OVER in c["detail"] for r in results for c in r["checks"])


def test_an_overdue_request_is_retried_once_the_backoff_ends(repo, monkeypatch):
    _suite_repo(repo)
    cfg = NS(
        ci=NS(
            full_suite_interval_s=400, full_suite_max_wait_s=50, full_suite_backoff_s=0, timeout_s=3600,
            suite_queue_grace_s=30,
        )
    )  # fmt: skip
    store = DR.store_for(repo)
    store.add(D.Request("T1", "a" * 40, 1000.0))
    store.note_unavailable(5000.0)  # backoff = 400 * 0.25 = 100 s
    monkeypatch.setattr(DR, "suite_idle", lambda c: False)  # a busy slot does not hold it back
    seen: list[str] = []
    spawn = lambda cmd, cwd, log: seen.append(cmd) or 4242  # noqa: E731
    DR.retry_overdue(repo, cfg, now=5099.0, spawn=spawn)
    assert seen == []  # inside the backoff
    got = DR.retry_overdue(repo, cfg, now=5101.0, spawn=spawn)
    assert len(seen) == 1 and "started" in got
    DR.retry_overdue(repo, cfg, now=5102.0, spawn=spawn)  # the fresh claim stands in front
    assert len(seen) == 1


def test_nothing_overdue_nothing_started(repo):
    _suite_repo(repo)
    cfg = NS(ci=NS(full_suite_interval_s=400, full_suite_max_wait_s=50, full_suite_backoff_s=0))
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1000.0))
    assert DR.retry_overdue(repo, cfg, now=1010.0, spawn=lambda *a: 1 / 0) == ""


def test_the_lazy_tick_calls_the_retry_outside_its_stage(repo, monkeypatch):
    _suite_repo(repo)
    called: list[float] = []
    monkeypatch.setattr(DR, "retry_overdue", lambda r, c, now, spawn=None: called.append(now) or "")
    monkeypatch.setattr(jobs, "launch", lambda *a, **k: 1)
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1.0))
    DR.mark_home(repo)
    ST.lazy(repo, via="complete")
    assert called


def test_a_custom_backoff_shorter_than_a_quarter_interval_is_not_held_by_the_claim(
    repo, monkeypatch
):
    _suite_repo(repo)
    monkeypatch.setattr(DR, "suite_idle", lambda c: False)
    cfg = NS(
        ci=NS(
            full_suite_interval_s=400, full_suite_max_wait_s=50, full_suite_backoff_s=20, timeout_s=3600,
            suite_queue_grace_s=30,
        )
    )  # fmt: skip
    DR.store_for(repo).add(D.Request("T1", "a" * 40, 1000.0))
    seen: list[str] = []
    spawn = lambda cmd, cwd, log: seen.append(cmd) or 4242  # noqa: E731
    DR.retry_overdue(repo, cfg, now=5000.0, spawn=spawn)  # claim at 5000
    DR.store_for(repo).note_unavailable(5010.0)
    DR.retry_overdue(repo, cfg, now=5040.0, spawn=spawn)  # claim is 40 s old: past the 20 s backoff
    assert len(seen) == 2


def test_the_backoff_reason_names_the_configured_wait():
    kw = {
        "requests": [D.Request("a", "s", 1000.0)],
        "interval_s": 14_400,
        "max_wait_s": 1,
        "idle": True,
    }
    why = D.due(now=100_500, last_start=0, last_unavailable=100_000, backoff_s=900, **kw)[1]
    assert "900 s" in why and "quarter" not in why
