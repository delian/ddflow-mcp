"""CP-backend-tmux: the `tmux` lane backend over the fake tmux server (no tmux program needed).

The cases fail on unfixed code: `ddflow.api.lane_backend_tmux`, `ddflow.services.lanes.tmux_plan`,
the tmux adapter and the `spawn.tmux_*` knobs did not exist, and `spawn_run.run` had no launcher
seam to hold a lane's supervisor in a pane.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.adapters.fakes.tmux import FakeTmux
from ddflow.api import lane_backend_tmux as LBT
from ddflow.api import spawn_run
from ddflow.config import Config
from ddflow.core import outcome as O
from ddflow.infra.log import EventLog
from ddflow.services.lanes import backend as B
from ddflow.services.lanes import foreign_ids as FI
from ddflow.services.lanes import registry as REG
from ddflow.services.lanes import tmux_plan as P

LANE = "lane-a"


@pytest.fixture
def world(repo, tmp_path):
    run_cli(repo, "init")
    fake = FakeTmux()
    be = LBT.TmuxBackend(fake)
    log = tmp_path / "lane-a.log"
    REG.write(REG.Entry(lane=LANE, repo=str(repo), item="X", log=str(log), master="boss"))
    sock = P.socket_name(Config().spawn.tmux_socket_prefix, repo)
    return repo, fake, be, sock, log


def _open(fake, sock, name=LANE):
    got = fake.run(
        sock, P.new_session(name, columns=80, rows=24, cwd="/", command=["x"]), timeout_s=1
    )
    assert got.ok


# -- the pure half ------------------------------------------------------------------------------
def test_the_socket_is_private_per_project_and_a_bad_prefix_reads_as_the_default(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    assert P.socket_name("ddflow", a) != P.socket_name("ddflow", b)
    assert P.socket_name("ddflow", a) == P.socket_name("ddflow", a)
    assert P.socket_name("Bad Prefix!", a).startswith("ddflow-")
    assert P.socket_name("fleet", a).startswith("fleet-")


def test_a_lane_id_is_the_session_name_only_when_tmux_can_hold_it():
    assert P.session_for("lane-a_1") == "lane-a_1"
    for bad in ("", "a:b", "a.b", "-x", "a b", "x" * 65):
        assert P.session_for(bad) == ""


def test_targets_are_exact_match_so_a_lane_id_that_prefixes_another_selects_neither():
    assert P.session_target("a") == "=a" and P.pane_target("a") == "=a:"
    assert P.type_text("a", "-rf") == ["send-keys", "-t", "=a:", "-l", "--", "-rf"]


def test_the_pane_command_waits_for_the_log_pipe_before_it_runs_the_lane():
    argv = P.new_session("a", columns=200, rows=50, cwd="/p", command=["py", "-m", "sup"])
    assert argv[argv.index("--") :][:4] == ["--", "sh", "-c", P.GATE]
    assert argv[-3:] == ["py", "-m", "sup"] and "read" in P.GATE and "exec" in P.GATE


@pytest.mark.parametrize(
    "text, ok",
    [("hello there", True), ("tab\tok", False), ("", False), ("   ", False), ("a\nb", False),
     ("a\rb", False), ("esc\x1b[A", False), ("nul\x00", False), ("a\tb", False), ("\ud800", False), ("x" * 13, False)],
)  # fmt: skip
def test_steer_text_is_one_printable_bounded_line(text, ok):
    assert (P.steer_problem(text, 12) == "") is ok


def test_tidy_drops_the_blank_rows_tmux_pads_a_pane_with():
    assert P.tidy("a  \n\nb\n\n\n   \n") == "a\n\nb"


def test_the_knobs_exist_with_safe_defaults():
    sp = Config().spawn
    assert sp.tmux_binary == "tmux" and sp.tmux_scope == []
    assert (sp.tmux_columns, sp.tmux_rows) == (200, 50)
    assert sp.tmux_steer_max_bytes == 4000 and sp.tmux_capture_lines == 200
    assert sp.tmux_timeout_s == 10.0 and sp.tmux_socket_prefix == "ddflow"


# -- steer ---------------------------------------------------------------------------------------
def test_steer_types_one_line_and_presses_enter(world):
    repo, fake, be, sock, _ = world
    _open(fake, sock)
    got = be.steer(repo, LANE, "please rerun the tests")
    assert got.exit == O.OK and got.data["lane"]["bytes"] == len(b"please rerun the tests")
    assert fake.session(sock, LANE).lines[-1] == "please rerun the tests"
    sent = [list(c[1]) for c in fake.calls if c[1][0] == "send-keys"]
    assert sent[0][-3:] == ["-l", "--", "please rerun the tests"] and sent[1][-1] == "Enter"


@pytest.mark.parametrize("text", ["", "two\nlines", "esc\x1b[A", "x" * 5000])
def test_steer_refuses_text_that_is_not_one_bounded_printable_line(world, text):
    repo, fake, be, sock, _ = world
    _open(fake, sock)
    got = be.steer(repo, LANE, text)
    assert got.exit == O.REFUSED
    assert not [c for c in fake.calls if c[1][0] == "send-keys"]


def test_steer_to_a_lane_without_a_live_session_is_refused_and_names_it(world):
    repo, _fake, be, _sock, _ = world
    got = be.steer(repo, LANE, "hi")
    assert got.exit == O.REFUSED and "no live tmux session" in got.reason


def test_steer_never_reaches_a_session_whose_name_only_starts_like_the_lane(world):
    repo, fake, be, sock, _ = world
    _open(fake, sock, LANE + "-2")
    assert be.steer(repo, LANE, "hi").exit == O.REFUSED
    assert not [c for c in fake.calls if c[1][0] == "send-keys"]


def test_steer_to_an_unknown_lane_fails_and_without_tmux_is_unavailable(world):
    repo, fake, be, _sock, _ = world
    assert be.steer(repo, "ghost", "hi").exit == O.FAIL
    fake.available = False
    got = be.steer(repo, LANE, "hi")
    assert got.exit == O.NOTHING and got.data["unavailable"] is True


# -- report and logs -----------------------------------------------------------------------------
def test_report_reads_the_pane_masks_secrets_and_drops_padding(world):
    repo, fake, be, sock, _ = world
    _open(fake, sock)
    fake.emit(sock, LANE, "building\ntoken ghp_" + "a1B2c3D4e5" * 4 + "\n\n\n")
    got = be.report(repo, LANE)
    assert got.exit == O.OK and got.data["lane"]["source"] == "pane" and got.data["lane"]["alive"]
    assert "building" in got.data["text"] and "ghp_" not in got.data["text"]
    assert got.data["lane"]["masked"] >= 1


def test_report_is_bounded_to_the_knob_lines_newest_last(world):
    repo, fake, be, sock, _ = world
    _open(fake, sock)
    fake.emit(sock, LANE, "\n".join(f"line{i}" for i in range(500)))
    got = be.report(repo, LANE)
    lines = got.data["text"].split("\n")
    assert len(lines) <= Config().spawn.tmux_capture_lines and lines[-1] == "line499"
    cap = next(c[1] for c in fake.calls if c[1][0] == "capture-pane")
    assert cap[cap.index("-S") + 1] == f"-{Config().spawn.tmux_capture_lines}"


def test_a_finished_lane_still_reports_from_its_log(world):
    repo, _fake, be, _sock, log = world
    log.write_text("start\nall done\n")
    got = be.report(repo, LANE)  # no session: it ended
    assert (
        got.exit == O.OK and got.data["lane"]["source"] == "log" and not got.data["lane"]["alive"]
    )
    assert got.data["text"].endswith("all done")


def test_logs_reads_the_log_tail_masked(world):
    repo, _fake, be, _sock, log = world
    log.write_text("one\ntwo ghp_" + "a1B2c3D4e5" * 4 + "\n")
    got = be.logs(repo, LANE)
    assert got.exit == O.OK and "one" in got.data["text"] and "ghp_" not in got.data["text"]


def test_report_without_tmux_and_no_session_is_unavailable_not_empty(world):
    repo, fake, be, _sock, _ = world
    fake.available = False
    assert be.report(repo, LANE).exit == O.NOTHING


# -- status and stop -----------------------------------------------------------------------------
def test_status_adds_the_tmux_handle_and_liveness_to_the_engines_answer(world, monkeypatch):
    repo, fake, be, sock, _ = world
    monkeypatch.setattr(
        spawn_run, "status", lambda r, lane, agent="": O.ok("spawn.status", lane={"id": lane})
    )
    got = be.status(repo, LANE)
    assert got.data["lane"]["tmux"] == {"target": f"{sock}:{LANE}", "alive": False}
    _open(fake, sock)
    assert be.status(repo, LANE).data["lane"]["tmux"]["alive"] is True


def test_stop_is_the_engines_and_kills_only_the_session_a_gone_supervisor_left(world, monkeypatch):
    repo, fake, be, sock, _ = world
    _open(fake, sock)
    monkeypatch.setattr(spawn_run, "stop", lambda r, lane, agent="": O.ok("spawn.stop"))
    assert be.stop(repo, LANE).exit == O.OK and fake.session(
        sock, LANE
    )  # a live stop kills nothing
    monkeypatch.setattr(
        spawn_run, "stop", lambda r, lane, agent="": O.refused("spawn.stop", "gone: it ended")
    )
    got = be.stop(repo, LANE)
    assert got.exit == O.REFUSED and got.data["tmux_session_killed"] is True
    assert fake.session(sock, LANE) is None


# -- start ---------------------------------------------------------------------------------------
def _engine(monkeypatch, repo, seen):
    """Stand in for the spawn engine's admission: run the launcher on a registered entry."""

    def run(r, *, template, item, agent="", launcher=None, depth=0):
        entry = REG.Entry(
            lane="lane-new", repo=str(r), item=item, log=str(Path(r) / "lane-new.log")
        )
        job = launcher(Path(r), entry, agent)
        seen.append(job)
        if job.exit != O.OK:
            return job
        return O.ok("spawn", text="started", lane={"id": entry.lane, "pid": job.data["pid"]})

    monkeypatch.setattr(spawn_run, "run", run)


def test_start_holds_the_supervisor_in_a_pane_and_pipes_its_log_before_releasing_it(
    world, monkeypatch
):
    repo, fake, be, sock, _ = world
    seen: list = []
    _engine(monkeypatch, repo, seen)
    got = be.start(repo, template="t", item="X", agent="boss")
    assert got.exit == O.OK and got.data["lane"]["pid"] > 0
    verbs = [c[1][0] for c in fake.calls if c[1][0] != "-V"]
    assert verbs == ["new-session", "pipe-pane", "send-keys"]  # the pipe is attached before release
    new = next(c[1] for c in fake.calls if c[1][0] == "new-session")
    assert new[new.index("-s") + 1] == "lane-new" and "ddflow.api.spawn_supervise" in new
    assert str(repo.resolve()) in new
    assert "lane-new.log" in fake.session(sock, "lane-new").pipe


def test_start_records_the_tmux_target_as_a_foreign_id(world, monkeypatch):
    repo, _fake, be, sock, _ = world
    _engine(monkeypatch, repo, [])
    got = be.start(repo, template="t", item="X", agent="boss")
    assert got.data["lane"]["tmux"] == {"target": f"{sock}:lane-new", "foreign_id": True}
    ids = FI.ledger(EventLog(repo, "boss").read_all())["lane-new"]
    assert [(f.backend, f.kind, f.value) for f in ids] == [("tmux", "target", f"{sock}:lane-new")]
    assert f"tmux -L {sock} attach" in got.data["text"]


def test_start_without_tmux_claims_nothing(world, monkeypatch):
    repo, fake, be, _sock, _ = world
    fake.available = False
    monkeypatch.setattr(spawn_run, "run", lambda *a, **k: pytest.fail("the engine must not run"))
    got = be.start(repo, template="t", item="X")
    assert (
        got.exit == O.NOTHING
        and got.data["unavailable"] is True
        and "nothing was claimed" in got.reason
    )


def test_a_session_that_cannot_be_piped_is_killed_and_the_start_fails(world, monkeypatch):
    repo, fake, be, sock, _ = world
    seen: list = []
    _engine(monkeypatch, repo, seen)
    real = fake.run

    def run(socket, args, *, timeout_s):
        if args[0] == "pipe-pane":
            return LBT.TmuxResult(1, err="boom")
        return real(socket, args, timeout_s=timeout_s)

    fake.run = run
    got = be.start(repo, template="t", item="X")
    assert (
        got.exit == O.FAIL and "pipe-pane" in got.reason and fake.session(sock, "lane-new") is None
    )


def test_a_refused_admission_starts_no_session(world, monkeypatch):
    repo, fake, be, _sock, _ = world
    monkeypatch.setattr(spawn_run, "run", lambda *a, **k: O.refused("spawn", "kill file present"))
    got = be.start(repo, template="t", item="X")
    assert got.exit == O.REFUSED and not [c for c in fake.calls if c[1][0] == "new-session"]


# -- the engine seam and the registry ------------------------------------------------------------
def test_the_engine_holds_the_supervisor_with_the_launcher_it_is_given(repo, monkeypatch):
    run_cli(repo, "init")
    released = []
    monkeypatch.setattr(spawn_run, "release", lambda *a, **k: released.append(a) or O.ok("r"))
    entry = REG.Entry(lane="l1", repo=str(repo), item="X", holder="l1")
    REG.write(entry)
    ok = spawn_run._detach(repo, entry, "c", lambda r, e, c: O.ok("spawn", pid=7))
    assert ok.data["pid"] == 7 and not released
    bad = spawn_run._detach(repo, entry, "c", lambda r, e, c: O.failed("spawn", "no pane"))
    assert bad.exit == O.FAIL and released and REG.read(repo, "l1").state == REG.FAILED


def test_the_tmux_backend_is_a_registry_entry_with_every_verb():
    be = B.backend_for("tmux")
    assert not isinstance(be, O.Outcome) and be.verbs == frozenset(B.VERBS)
    assert "tmux" in B.backends() and "spawn" in B.backends()


# -- honest failures (review round 1) -------------------------------------------------------------
def _failing(fake, verb, result):
    real = fake.run

    def run(socket, args, *, timeout_s):
        return result if args[0] == verb else real(socket, args, timeout_s=timeout_s)

    fake.run = run


def test_a_tmux_timeout_is_not_read_as_the_lane_having_ended(world):
    repo, fake, be, sock, log = world
    log.write_text("stale\n")
    _open(fake, sock)
    _failing(fake, "capture-pane", LBT.TmuxResult(124, err="tmux timed out"))
    got = be.report(repo, LANE)
    assert (
        got.exit == O.FAIL and "could not read" in got.reason
    )  # not the stale log, not alive=False
    _failing(fake, "has-session", LBT.TmuxResult(124, err="tmux timed out"))
    steer = be.steer(repo, LANE, "hi")
    assert steer.exit == O.FAIL and "could not say" in steer.reason


def test_status_says_unknown_not_dead_when_tmux_could_not_answer(world, monkeypatch):
    repo, fake, be, _sock, _ = world
    monkeypatch.setattr(spawn_run, "status", lambda r, lane, agent="": O.ok("s", lane={"id": lane}))
    _failing(fake, "has-session", LBT.TmuxResult(124, err="tmux timed out"))
    assert be.status(repo, LANE).data["lane"]["tmux"]["alive"] is None


def test_an_unreadable_log_is_a_failure_not_an_empty_report(world, tmp_path):
    repo, _fake, be, _sock, log = world
    log.mkdir()  # exists, but is no file
    assert be.report(repo, LANE).exit == O.FAIL
    assert be.logs(repo, LANE).exit == O.FAIL


def test_a_log_that_does_not_exist_yet_is_empty_not_an_error(world):
    repo, _fake, be, _sock, _log = world
    got = be.logs(repo, LANE)
    assert got.exit == O.OK and "empty" in got.data["text"]


def test_the_log_tail_is_bounded_by_its_knob(world, monkeypatch):
    repo, _fake, be, _sock, log = world
    log.write_text("".join(f"row{i:04d}\n" for i in range(2000)))
    assert Config().spawn.tmux_log_tail_bytes == 65536
    cfg = Config()
    cfg.spawn.tmux_log_tail_bytes = 40
    monkeypatch.setattr(LBT, "_load", lambda r, a: (None, cfg, None))
    through = be.logs(repo, LANE)  # the knob reaches the reader: only the last rows fit
    assert through.exit == O.OK and through.data["text"].splitlines()[-1] == "row1999"
    assert len(through.data["text"]) <= 40
    text = LBT._log_tail(str(log), 10_000, 90)
    assert text.splitlines()[-1] == "row1999" and len(text) <= 90
    assert LBT._log_tail(str(log), 10, 0) == ""


def test_a_launch_that_cannot_clean_up_says_the_session_may_still_run(world, monkeypatch):
    repo, fake, be, sock, _ = world
    _engine(monkeypatch, repo, [])
    _failing(fake, "pipe-pane", LBT.TmuxResult(1, err="boom"))
    real = fake.run

    def run(socket, args, *, timeout_s):
        if args[0] in ("kill-session", "has-session"):
            return LBT.TmuxResult(124, err="tmux timed out")
        return real(socket, args, timeout_s=timeout_s)

    fake.run = run
    got = be.start(repo, template="t", item="X")
    assert (
        got.exit == O.FAIL
        and "may still run" in got.reason
        and f"-L {sock} kill-session -t =lane-new" in got.reason
    )


def test_the_attach_hint_names_the_configured_program(world, monkeypatch):
    repo, _fake, be, sock, _ = world
    _engine(monkeypatch, repo, [])
    got = be.start(repo, template="t", item="X")
    assert f"attach: tmux -L {sock} attach -t =lane-new" in got.data["text"]
    cfg = Config()
    cfg.spawn.tmux_binary = "/opt/t/bin/tmux"
    monkeypatch.setattr(LBT, "_load", lambda r, a: (None, cfg, None))
    again = LBT.TmuxBackend(FakeTmux()).start(repo, template="t", item="X")
    assert f"attach: /opt/t/bin/tmux -L {sock} attach" in again.data["text"]


def test_a_gone_session_is_told_from_a_failure_to_run():
    from ddflow.adapters.tmux import TmuxResult

    assert TmuxResult(1, err="can't find session: x").gone
    assert TmuxResult(1, err="no server running on /tmp/x").gone
    assert not TmuxResult(124, err="tmux timed out").gone
    assert not TmuxResult(127, err="no server running", available=False).gone
    assert not TmuxResult(1, err="duplicate session: x").gone
    assert TmuxResult(1, err="error connecting to /tmp/s (No such file or directory)").gone
    assert not TmuxResult(1, err="error connecting to /tmp/s (Permission denied)").gone


def test_a_taken_session_name_is_never_killed_by_a_failed_launch(world, monkeypatch):
    repo, fake, be, sock, _ = world
    _engine(monkeypatch, repo, [])
    _open(fake, sock, "lane-new")  # a live session already holds the name
    got = be.start(repo, template="t", item="X")
    assert got.exit == O.FAIL and "duplicate session" in got.reason
    assert fake.session(sock, "lane-new") is not None
    assert not [c for c in fake.calls if c[1][0] == "kill-session"]


def test_a_timeout_of_new_session_kills_nothing_and_names_the_check(world, monkeypatch):
    repo, fake, be, sock, _ = world
    _engine(monkeypatch, repo, [])
    _open(fake, sock, "lane-new")  # ownership of a timed-out launch is unknown
    _failing(fake, "new-session", LBT.TmuxResult(124, err="tmux timed out"))
    got = be.start(repo, template="t", item="X")
    assert got.exit == O.FAIL and "may have been created" in got.reason
    assert f"-L {sock} has-session -t =lane-new" in got.reason
    assert f"tmux -L {sock} kill-session -t =lane-new`" in got.reason  # the private socket, whole
    assert not [c for c in fake.calls if c[1][0] == "kill-session"]
    assert fake.session(sock, "lane-new") is not None


def test_a_steer_waits_for_the_lanes_other_steer_and_fails_honestly_when_it_cannot(
    world, monkeypatch
):
    from ddflow.infra import fsio

    repo, fake, be, sock, _ = world
    _open(fake, sock)
    cfg = Config()
    cfg.spawn.tmux_timeout_s = 0.2
    monkeypatch.setattr(LBT, "_load", lambda r, a: (None, cfg, None))
    with fsio.file_lock(repo / REG.DIR / f"{LANE}.steer.lock"):
        got = be.steer(repo, LANE, "second")
    assert got.exit == O.FAIL and "in progress" in got.reason
    assert not [c for c in fake.calls if c[1][0] == "send-keys"]
    assert be.steer(repo, LANE, "after").exit == O.OK


def test_zero_lines_reads_none_not_everything():
    assert LBT._last(["a", "b"], 0) == [] and LBT._last(["a", "b"], 1) == ["b"]


def test_a_non_finite_timeout_is_refused_by_its_knob_check():
    from ddflow.config_sections._docs import KNOB
    from ddflow.config_sections.spawn import SpawnConfig

    check = SpawnConfig.__dataclass_fields__["tmux_timeout_s"].metadata[KNOB].check
    for bad in (float("inf"), float("nan"), True, "10"):
        assert check(bad)
    assert not check(5) and not check(0.5) and not check(86400)
    assert check(86401) and check(10**400)  # past a day (or too big for a float) is refused


def test_zero_capture_lines_refuse_the_report_and_zero_log_lines_read_none(world, monkeypatch):
    repo, _fake, be, _sock, log = world
    log.write_text("a\nb\n")
    assert LBT._log_tail(str(log), 0, 100) == ""
    cfg = Config()
    cfg.spawn.tmux_capture_lines = 0
    monkeypatch.setattr(LBT, "_load", lambda r, a: (None, cfg, None))
    assert be.report(repo, LANE).exit == O.REFUSED


def test_a_successful_steer_runs_both_sends_while_it_holds_the_lane_lock(world, monkeypatch):
    from ddflow.infra import fsio

    repo, fake, be, sock, _ = world
    _open(fake, sock)
    held = []
    real_lock = fsio.file_lock

    def lock(path, timeout_s=None, **kw):
        held.append(("enter", Path(path).name))
        cm = real_lock(path, timeout_s, **kw)

        class Ctx:
            def __enter__(self_):
                return cm.__enter__()

            def __exit__(self_, *a):
                held.append(("exit", len([c for c in fake.calls if c[1][0] == "send-keys"])))
                return cm.__exit__(*a)

        return Ctx()

    monkeypatch.setattr(fsio, "file_lock", lock)
    assert be.steer(repo, LANE, "go").exit == O.OK
    assert held == [("enter", f"{LANE}.steer.lock"), ("exit", 2)]  # both sends happened inside


def test_a_tmux_that_vanishes_after_the_probe_keeps_the_unavailable_exit_and_cleans_up(
    world, monkeypatch
):
    repo, fake, be, sock, _ = world
    released = []
    monkeypatch.setattr(spawn_run, "release", lambda *a, **k: released.append(a) or O.ok("r"))
    monkeypatch.setattr(REG, "update", lambda *a, **k: None)
    entry = REG.Entry(lane="lane-new", repo=str(repo), item="X", log=str(repo / "l.log"))
    _failing(fake, "new-session", LBT.TmuxResult(127, err="gone", available=False))
    ctx = LBT._Ctx(repo, Config(), fake)
    got = spawn_run._detach(repo, entry, "c", lambda r, e, c: be._launch(ctx, r, e))
    assert got.exit == O.NOTHING and got.data["unavailable"] is True and released
    second = FakeTmux()  # a fresh server: new-session works, pipe-pane then cannot run
    _failing(second, "pipe-pane", LBT.TmuxResult(127, err="gone", available=False))
    again = be._launch(LBT._Ctx(repo, Config(), second), repo, entry)
    assert again.exit == O.NOTHING and again.data["unavailable"] is True
    assert second.session(sock, "lane-new") is None  # the half-started session was cleaned up
    assert not [c for c in second.calls if c[1][0] == "send-keys"]  # never released without a pipe


def test_a_steer_with_tmux_vanishing_mid_way_is_unavailable_and_names_the_partial_delivery(world):
    repo, fake, be, sock, _ = world
    _open(fake, sock)
    real = fake.run
    sends = []

    def run(socket, args, *, timeout_s):
        if args[0] == "send-keys":
            sends.append(args)
            if len(sends) == 2:
                return LBT.TmuxResult(127, err="gone", available=False)
        return real(socket, args, timeout_s=timeout_s)

    fake.run = run
    got = be.steer(repo, LANE, "go")
    assert got.exit == O.NOTHING and got.data["unavailable"] is True
    assert "may already be typed" in got.reason
    sends.clear()
    fake.run = lambda s, a, timeout_s: (
        LBT.TmuxResult(127, err="gone", available=False)
        if a[0] == "send-keys"
        else real(s, a, timeout_s=timeout_s)
    )
    first = be.steer(repo, LANE, "go")
    assert first.exit == O.NOTHING and "may already be typed" not in first.reason


def test_a_tail_cut_mid_line_never_shows_the_masker_half_a_secret(world):
    _repo, _fake, _be, _sock, log = world
    secret = "ghp_" + "a1B2c3D4e5" * 4
    log.write_text("x" * 7 + secret + "\nlast line\n")
    cut = (
        len("last line\n") + len(secret) - 1 + 1
    )  # the byte budget cuts after the secret's first char
    text = LBT._log_tail(str(log), 50, cut)
    assert secret[1:] not in text and "hp_" not in text and text.endswith("last line")
    whole = LBT._log_tail(str(log), 50, 10_000)
    assert secret in whole  # an uncut log is read whole (the masker runs on it afterwards)


def test_a_timeout_on_the_text_call_says_the_delivery_is_unknown(world):
    repo, fake, be, sock, _ = world
    _open(fake, sock)
    _failing(fake, "send-keys", LBT.TmuxResult(124, err="tmux timed out"))
    got = be.steer(repo, LANE, "go")
    assert got.exit == O.FAIL and "may already be typed" in got.reason


def test_a_cut_that_lands_on_a_line_start_keeps_that_whole_line(world):
    _repo, _fake, _be, _sock, log = world
    log.write_text("old\nlast line\n")
    assert LBT._log_tail(str(log), 50, 10) == "last line"  # the window is exactly the last line
    assert (
        LBT._log_tail(str(log), 50, 9) == ""
    )  # one byte less cuts it mid-line: dropped, not shown
