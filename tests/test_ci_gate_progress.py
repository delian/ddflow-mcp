"""B-ci-gate-silent-progress: `ddflow gate run ci` captured its child's output, so a foreground
caller saw nothing while the run queued for the suite lock or tested. The gate now says, on a
bounded interval, which stage it is in, read from the suite lock's own state."""

from __future__ import annotations

import time
from pathlib import Path

from ddflow.api.gates import _run as GR
from ddflow.config import Config
from ddflow.services import suitelock as SL


def _cfg() -> Config:
    c = Config()
    c.ci.max_concurrent_suites = 1
    c.suites.max_concurrent = 1
    return c


def test_progress_text_with_no_suite_entry_says_so(tmp_path: Path):
    text = SL.progress_text(_cfg(), "agent-a", 12.0, tmp_path)
    assert "12s" in text and "no suite lock entry" in text


def test_progress_text_says_testing_when_the_agent_holds_a_slot(tmp_path: Path):
    with SL.hold(_cfg(), "agent-a", tmp_path, say=lambda _t: None):
        text = SL.progress_text(_cfg(), "agent-a", 40.0, tmp_path)
    assert "held under this agent id" in text and "40s" in text


def test_progress_text_gives_the_lock_counts_when_another_holds_the_slot(tmp_path: Path):
    with SL.hold(_cfg(), "agent-b", tmp_path, say=lambda _t: None):
        text = SL.progress_text(_cfg(), "agent-a", 5.0, tmp_path)
    assert "1 suite running" in text and "testing" not in text


def test_lock_free_selected_tests_report_their_own_progress(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    from ddflow.services.ci import runner_stages
    from ddflow.services.cmdrunner import CommandRun

    cfg = _cfg()
    cfg.ci.suite_scope = "off"
    scope = SimpleNamespace(
        scope="selected", command="pytest tests/test_sample.py", always_command="", skip="", ok={}
    )
    seen = []
    monkeypatch.setenv(SL.RUN_ID_ENV, "selected-run")
    monkeypatch.setattr(SL, "state_dir", lambda: tmp_path)

    def run(_runner, *_args, **_kwargs):
        seen.append(
            (
                SL.progress_text(cfg, "agent-a", 5, run_id="selected-run"),
                SL.progress_text(cfg, "agent-a", 5, run_id="other-run"),
            )
        )
        return CommandRun("ran", code=0, out="1 passed in 0.01s", elapsed_s=1.0)

    monkeypatch.setattr(runner_stages.CommandRunner, "run", run)
    with SL.hold(cfg, "agent-a", tmp_path, say=lambda _t: None, run_id="other-run"):
        runner_stages._execute(cfg, tmp_path, "true", scope, 30)
        after = SL.progress_text(cfg, "agent-a", 5, run_id="selected-run")

    hooks, selected = seen
    assert "suite lock: 1 suite running" in hooks[0]
    assert "running tests without a suite slot" in selected[0]
    assert "this run holds a suite slot" in selected[1]
    assert "running tests" not in after


def test_a_longer_holder_label_is_not_mistaken_for_the_agent(tmp_path: Path):
    with SL.hold(_cfg(), "agent-ab", tmp_path, say=lambda _t: None):
        text = SL.progress_text(_cfg(), "agent-a", 5.0, tmp_path)
    assert "held under this agent id" not in text


def test_the_watcher_speaks_on_an_interval_and_stops_with_the_run():
    lines: list[str] = []
    cfg = _cfg()
    cfg.ci.progress_s = 0.05
    with GR._progress_watch(cfg, "agent-a", lines.append, text=lambda s: f"t={s >= 0}"):
        time.sleep(0.4)
    n = len(lines)
    assert n >= 2, lines
    time.sleep(0.2)
    assert len(lines) == n  # nothing after the run ended


def test_a_zero_interval_keeps_the_gate_silent():
    lines: list[str] = []
    cfg = _cfg()
    cfg.ci.progress_s = 0
    with GR._progress_watch(cfg, "agent-a", lines.append, text=lambda s: "x"):
        time.sleep(0.2)
    assert lines == []


def _guarded_with(monkeypatch, gate: str, agent: str = "lane-x", it=None, log=None) -> list[str]:
    from contextlib import contextmanager

    seen: list[str] = []

    @contextmanager
    def fake_watch(cfg, agent):
        seen.append(agent)
        yield

    monkeypatch.setattr(GR, "_progress_watch", fake_watch)
    monkeypatch.setattr(GR, "_execute", lambda *a, **k: "done")
    monkeypatch.setattr(GR.RUN, "terminating", lambda _e: __import__("contextlib").nullcontext())
    monkeypatch.setattr(GR.RUN, "clear_started", lambda _m: None)
    run = {"started_on": "", "started_at": "", "gates": {}, "forced": False, "marker": None}
    assert GR._guarded(log, _cfg(), None, agent, it, "it", gate, **run) == "done"
    return seen


def test_the_ci_gate_run_is_watched_and_other_gates_are_not(monkeypatch):
    assert _guarded_with(monkeypatch, "ci") == ["lane-x"]
    assert _guarded_with(monkeypatch, "critic") == []


def test_no_line_is_said_after_the_run_ended():
    import threading

    lines: list[str] = []
    entered, release = threading.Event(), threading.Event()

    def slow_text(_elapsed: float) -> str:
        entered.set()
        release.wait(5)
        return "late"

    cfg = _cfg()
    cfg.ci.progress_s = 0.02
    with GR._progress_watch(cfg, "agent-a", lines.append, text=slow_text):
        assert entered.wait(3)  # a line is being made as the run ends
        threading.Timer(0.3, release.set).start()
    time.sleep(0.2)
    assert lines == []  # the line made after the run ended is dropped


def test_without_an_agent_argument_the_lease_holder_is_watched(monkeypatch):
    from types import SimpleNamespace as NS

    it = NS(lease=NS(holder="lease-lane"))
    assert _guarded_with(monkeypatch, "ci", agent="", it=it, log=NS(agent_id="log-lane")) == [
        "lease-lane"
    ]


def test_without_agent_or_lease_the_log_agent_is_watched(monkeypatch):
    from types import SimpleNamespace as NS

    it = NS(lease=None)
    assert _guarded_with(monkeypatch, "ci", agent="", it=it, log=NS(agent_id="log-lane")) == [
        "log-lane"
    ]


def test_a_thread_that_cannot_start_never_stops_the_run(monkeypatch):
    def refuse(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(GR.threading.Thread, "start", refuse)
    cfg = _cfg()
    cfg.ci.progress_s = 0.05
    ran: list[int] = []
    with GR._progress_watch(cfg, "agent-a", lambda _t: None, text=lambda s: "x"):
        ran.append(1)
    assert ran == [1]


def test_a_missing_config_keeps_the_watcher_silent():
    with GR._progress_watch(None, "agent-a", lambda _t: None):
        pass


def test_progress_text_distinguishes_active_and_waiting_runs_under_same_agent(tmp_path: Path):
    import threading

    from ddflow.services import suitequeue as SQ

    cfg = _cfg()
    cfg.ci.suite_wait_s = 30.0
    entered = threading.Event()
    release = threading.Event()
    queue_dir = tmp_path / SL.QUEUE

    def active_holder():
        with SL.hold(cfg, "agent-a", tmp_path, say=lambda _t: None, run_id="run-1"):
            entered.set()
            release.wait(30)

    t1 = threading.Thread(target=active_holder, daemon=True)
    t1.start()
    assert entered.wait(10)

    # Start a second run under the same agent id; it will block in the queue.
    def waiter():
        with SL.hold(cfg, "agent-a", tmp_path, say=lambda _t: None, wait_s=30.0, run_id="run-2"):
            pass

    t2 = threading.Thread(target=waiter, daemon=True)
    t2.start()
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            tickets = list(queue_dir.glob("*.ticket"))
            if tickets and SQ.read_note(tickets[0]).get("run_id") == "run-2":
                break
            time.sleep(0.02)
        tickets = list(queue_dir.glob("*.ticket"))
        assert tickets and SQ.read_note(tickets[0]).get("run_id") == "run-2"

        active_text = SL.progress_text(cfg, "agent-a", 40.0, tmp_path, run_id="run-1")
        waiting_text = SL.progress_text(cfg, "agent-a", 15.0, tmp_path, run_id="run-2")
        other_text = SL.progress_text(cfg, "agent-a", 5.0, tmp_path, run_id="run-3")

        assert "this run holds a suite slot" in active_text
        assert "1 suite running, 1 waiting" in active_text
        assert "40s" in active_text

        assert "queued" in waiting_text
        assert "holds a suite slot" not in waiting_text
        assert "held under this agent id" not in waiting_text
        assert "1 suite running, 1 waiting" in waiting_text
        assert "15s" in waiting_text

        assert "suite lock: 1 suite running, 1 waiting" in other_text
        assert "holds a suite slot" not in other_text
        assert "queued" not in other_text
    finally:
        release.set()
        t1.join(timeout=3)
        t2.join(timeout=3)


def test_guarded_binds_distinct_run_identity_for_ci_and_restores_env(monkeypatch):
    seen_ids: list[str | None] = []
    monkeypatch.setenv(SL.RUN_ID_ENV, "outer-id")
    monkeypatch.setattr(
        GR, "_progress_watch", lambda *a, **k: __import__("contextlib").nullcontext()
    )
    monkeypatch.setattr(
        GR, "_execute", lambda *a, **k: seen_ids.append(GR.ENV.get(SL.RUN_ID_ENV)) or "done"
    )
    monkeypatch.setattr(GR.RUN, "terminating", lambda _e: __import__("contextlib").nullcontext())
    monkeypatch.setattr(GR.RUN, "clear_started", lambda _m: None)

    run = {"started_on": "", "started_at": "", "gates": {}, "forced": False, "marker": None}
    assert GR._guarded(None, _cfg(), None, "lane-x", None, "it", "ci", **run) == "done"
    assert GR._guarded(None, _cfg(), None, "lane-x", None, "it", "ci", **run) == "done"
    assert GR.ENV.get(SL.RUN_ID_ENV) == "outer-id"
    assert len(seen_ids) == 2
    assert seen_ids[0] and seen_ids[1]
    assert seen_ids[0] != seen_ids[1]
    assert seen_ids[0] != "outer-id"

    assert GR._guarded(None, _cfg(), None, "lane-x", None, "it", "critic", **run) == "done"
    assert seen_ids[2] == "outer-id"


def test_progress_text_deterministic_fixture_active_vs_queued_same_agent(tmp_path: Path):
    import json

    from ddflow.infra import fsio
    from ddflow.services import suitequeue as SQ

    cfg = _cfg()
    # Active slot 0 held by agent-a under run-1
    with fsio.file_lock(tmp_path / f"{SL.NAME}.0.lock", 1.0):
        SL._write_holder_note(
            tmp_path / f"{SL.NAME}.0.holder", "agent-a", time.time(), None, "run-1"
        )
        # Queued ticket for agent-a under run-2
        qdir = tmp_path / SL.QUEUE
        qdir.mkdir(parents=True, exist_ok=True)
        ticket = qdir / f"{time.time_ns():020d}-agent_a.ticket"
        SQ.write_note(ticket, "item", 60.0, "agent_a")
        note = SQ.read_note(ticket)
        note["run_id"] = "run-2"
        ticket.write_text(json.dumps(note))

        t1 = SL.progress_text(cfg, "agent-a", 40.0, tmp_path, run_id="run-1")
        t2 = SL.progress_text(cfg, "agent-a", 15.0, tmp_path, run_id="run-2")
        t3 = SL.progress_text(cfg, "agent-a", 5.0, tmp_path, run_id="run-3")

    assert "this run holds a suite slot" in t1 and "1 suite running, 1 waiting" in t1
    assert "queued" in t2 and "holds a suite slot" not in t2 and "1 suite running, 1 waiting" in t2
    assert "suite lock: 1 suite running, 1 waiting" in t3 and "queued" not in t3
