"""Whether a lane's client really runs the guard ddflow wrote for it (B478b52204e; operator, Q152da67124):
the check command leaves a mark; a tool call the guard had to see, with no mark, means it did not run."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace as NS

import pytest
from _wait import scaled, wait_until
from test_lane_hooks import _isolated_git, approved, tree  # noqa: F401 -- fixtures
from test_spawn_run import _clean_env, _wrapper, proj, run, spawn  # noqa: F401 -- fixtures

from ddflow.api import spawn_supervise as S
from ddflow.config import Config
from ddflow.infra import proc as P
from ddflow.services import inbox as IB
from ddflow.services.lanes import ended as EN
from ddflow.services.lanes import registry as REG
from ddflow.services.swarm import lanehooks as LH
from ddflow.services.swarm import lanehooks_guard as GD


def tool(name="bash"):
    return NS(event="tool", fields={"name": name}, seq=1)


def prepared(tree, harness="kilo", **kw):  # noqa: F811
    repo, wt, home = tree
    got = LH.prepare(repo, wt, home, harness, "lane-x", state=approved(harness), **kw)
    assert isinstance(got, LH.Prepared), got
    return home


def left(home):
    """Whether the guard left its mark since the last launch."""
    w = LH.watch(home, 60)
    return GD.marked(w.mark, w.laid)


def ask_guard(home):
    """Run the check command as the client's hook does."""
    argv = json.loads((home / LH.DIR_NAME / LH.MANIFEST).read_text())["argv"]
    call = json.dumps({"tool_name": "bash", "tool_input": {"command": "ls"}, "cwd": str(home)})
    return P.capture(argv, timeout=120, input=call)


def test_the_check_leaves_its_mark_and_a_new_launch_starts_without_one(tree):  # noqa: F811
    home = prepared(tree)
    assert not left(home)
    got = ask_guard(home)
    assert got.returncode == 0, got.stderr
    assert left(home)
    prepared(tree)
    assert not left(home), "an earlier run's mark proves nothing about this one"


def test_a_mark_that_cannot_be_written_never_stops_the_check(tree):  # noqa: F811
    home = prepared(tree)
    mark = GD.mark_path(home, LH.DIR_NAME)
    mark.unlink()
    got = ask_guard(home)
    assert got.returncode == 0 and "Traceback" not in got.stderr, got.stderr


def test_a_full_disk_does_not_keep_the_guard_from_leaving_its_mark(tree):  # noqa: F811
    """The file is there from the launch: the check writes no byte and makes no file."""
    home = prepared(tree)
    mark = GD.mark_path(home, LH.DIR_NAME)
    before = sorted(mark.parent.iterdir()), mark.stat().st_ino
    ask_guard(home)
    assert left(home) and mark.stat().st_size == 0
    assert (sorted(mark.parent.iterdir()), mark.stat().st_ino) == before


def test_a_mark_is_seen_however_coarse_the_file_times_are(tree):  # noqa: F811
    """FAT keeps two seconds: a check within them must not leave the date the launch gave."""
    home = prepared(tree)
    laid = LH.watch(home, 60).laid
    ask_guard(home)
    assert abs(GD.mark_path(home, LH.DIR_NAME).stat().st_mtime_ns - laid) > 10**9 * 86_400


def test_the_consented_plugin_text_is_unchanged(tree):  # noqa: F811
    """The mark is in the argv, data the template takes: nobody has to consent again."""
    from ddflow.services.swarm import lanehooks_plugin as PL

    assert PL.digest() == PL.content_digest(PL.TEMPLATE, "sha256") and GD.MARK not in PL.TEMPLATE
    home = prepared(tree)
    plugin = next(home.rglob(PL.FILE_NAME)).read_text()
    assert GD.MARK in plugin


def test_the_guard_is_judged_a_grace_time_after_the_first_call_it_had_to_see(tree):  # noqa: F811
    home = prepared(tree)
    w = LH.watch(home, 60)
    w.event(NS(event="usage", fields={}), 0.0)
    assert w.verdict(1e6) == "", "no tool was called"
    w.event(tool(), 10.0)
    w.event(tool(), 50.0)
    assert w.verdict(69.0) == ""
    assert w.verdict(70.0) == GD.NOT_LOADED
    w = LH.watch(home, 60)
    w.event(tool(), 10.0)
    ask_guard(home)
    assert w.verdict(11.0) == GD.LOADED


def test_a_client_that_asks_about_some_tools_is_judged_by_those_only(tree):  # noqa: F811
    home = prepared(tree, "claude")
    w = LH.watch(home, 60)
    w.event(tool("Read"), 1.0)
    assert w.asked_at is None
    w.event(tool("Edit"), 2.0)
    assert w.asked_at == 2.0
    w = GD.Watch(home / "m", 0, 60, "^Bash$|^apply_patch$", ("command_execution", "file_change"))
    w.event(tool("web_search"), 1.0)
    assert w.asked_at is None
    w.event(tool("command_execution"), 2.0)
    assert w.asked_at == 2.0


def test_a_lane_that_never_had_a_blocking_guard_is_not_judged(tree):  # noqa: F811
    assert LH.watch(prepared(tree, "gemini"), 60) is None


@pytest.mark.parametrize("full_access", [False, True])
def test_a_full_access_lane_is_stopped_and_any_other_goes_on_not_guarded(
    tree,  # noqa: F811
    full_access,
    monkeypatch,
):
    repo, _wt, _home = tree
    home = prepared(tree)
    REG.write(REG.Entry("lane-x", str(repo), item="X-1", master="coord", home=str(home)))
    stops, done = [], threading.Event()
    e = REG.read(repo, "lane-x")
    w = S._GuardWatch(repo, e, full_access, lambda *a: stops.append(a), done, 0.05)
    w.event(tool())
    w._timer.join(10)
    assert REG.read(repo, "lane-x").guard == GD.NOT_LOADED
    assert stops == ([(GD.SIGNAL, GD.SIGNAL, GD.WHY)] if full_access else [])
    (told,) = IB.pending(repo, "coord")
    assert "lane-x" in told.text
    assert ("was stopped" if full_access else "goes on, guard not loaded") in told.text


def test_a_lane_whose_guard_ran_is_left_alone(tree, monkeypatch):  # noqa: F811
    repo, _wt, _home = tree
    home = prepared(tree)
    ask_guard(home)
    REG.write(REG.Entry("lane-x", str(repo), master="coord", home=str(home)))
    w = S._GuardWatch(
        repo,
        REG.read(repo, "lane-x"),
        True,
        lambda *a: pytest.fail("stopped"),
        threading.Event(),
        0.05,
    )
    w.event(tool())
    w._timer.join(10)
    assert REG.read(repo, "lane-x").guard == GD.LOADED and not IB.pending(repo, "coord")


def test_the_stop_has_an_end_class_and_a_next_move_of_its_own():
    assert (
        EN.classify(NS(state="exited", exit_code=0, detail=""), signals=[GD.SIGNAL]) == EN.UNGUARDED
    )
    sentence, command = EN.move_for(EN.UNGUARDED, "lane-x")
    assert "guard" in sentence and command == "ddflow spawn status lane-x"


def test_the_supervisor_shows_every_stream_event_to_the_guard_watch(tree, monkeypatch):  # noqa: F811
    """The wiring of `supervise`: the tee hands each event to what `_heard` makes."""
    from ddflow.services.lanes import watchdog as WD

    repo, _wt, _home = tree
    home = prepared(tree)
    REG.write(REG.Entry("lane-x", str(repo), home=str(home)))
    stops, done = [], threading.Event()
    w = S._GuardWatch(repo, REG.read(repo, "lane-x"), True, lambda *a: stops.append(a), done, 0.05)
    stream = [NS(event="started", fields={}, seq=0), tool()]
    driver = NS(events=lambda _h, _idle=None: iter(stream))
    tee = S.Tee(driver, repo, "lane-x", 10_000, S._heard(WD.Watchdog(0, 0, 0.0), w))
    assert [e.event for e in tee.events(None)] == ["started", "tool"]
    w._timer.join(10)
    assert stops, "the lane went on unguarded"


@pytest.mark.parametrize("full_access", [False, True])
def test_a_mark_that_cannot_be_left_is_not_called_an_unloaded_guard(
    tree,  # noqa: F811
    full_access,
):
    """The guard ran but could not leave its mark: that is said as it is. A full-access lane is
    stopped all the same, for nothing shows that it is guarded."""
    repo, _wt, _home = tree
    home = prepared(tree)
    REG.write(REG.Entry("lane-x", str(repo), master="coord", home=str(home)))
    stops = []
    w = S._GuardWatch(
        repo,
        REG.read(repo, "lane-x"),
        full_access,
        lambda *a: stops.append(a),
        threading.Event(),
        0.05,
    )
    GD.mark_path(home, LH.DIR_NAME).unlink()  # for every user, root too: it cannot be dated
    assert ask_guard(home).returncode == 0
    w.event(tool())
    w._timer.join(10)
    assert REG.read(repo, "lane-x").guard == GD.UNPROVEN
    assert [a[2] for a in stops] == ([GD.why(GD.UNPROVEN)] if full_access else [])
    (told,) = IB.pending(repo, "coord")
    assert "cannot be told" in told.text and GD.WHY not in told.text
    assert "not guarded" not in told.text and "not loaded" not in told.text


@pytest.mark.parametrize(
    "ran,code,signals",
    [(False, 0, []), (True, 0, []), (False, 1, []), (False, None, []), (False, 0, ["stopped"])],
)
def test_a_run_shorter_than_the_grace_time_is_judged_at_its_end(
    tree,  # noqa: F811
    ran,
    code,
    signals,
):
    """A client that exited by itself waited for its hooks: no mark then means no guard. After a
    crash or a stop the check may have been cut off, and nothing is said."""
    repo, _wt, _home = tree
    home = prepared(tree)
    REG.write(REG.Entry("lane-x", str(repo), master="coord", home=str(home)))
    e = REG.read(repo, "lane-x")
    w = S._GuardWatch(repo, e, True, lambda *a: pytest.fail("stopped"), threading.Event(), 60)
    w.event(tool())
    if ran:
        ask_guard(home)
    w.close()
    w.ended(code, signals)
    want = "" if code != 0 or signals else GD.LOADED if ran else GD.NOT_LOADED
    assert REG.read(repo, "lane-x").guard == want
    told = IB.pending(repo, "coord")
    assert len(told) == (want == GD.NOT_LOADED)
    assert all("has ended, with full access" in m.text for m in told)


def test_a_judgement_is_told_once(tree):  # noqa: F811
    repo, _wt, _home = tree
    home = prepared(tree)
    REG.write(REG.Entry("lane-x", str(repo), master="coord", home=str(home)))
    e = REG.read(repo, "lane-x")
    w = S._GuardWatch(repo, e, False, lambda *a: None, threading.Event(), 0.05)
    w.event(tool())
    w.ended(0, [])  # it waits for the timer's own judgement, or takes its place
    w.ended(0, [])
    assert len(IB.pending(repo, "coord")) == 1


@pytest.mark.parametrize(
    "damage",
    [
        None,
        "",
        "not json",
        "[]",
        "{}",
        '{"level": "prevent"}',
        '{"level": "prevent", "mark_laid": "x", "matcher": ""}',
        '{"level": "prevent", "mark_laid": 5}',
        '{"level": "prevent", "mark_laid": 5, "matcher": "["}',
        '{"level": "prevent", "mark_laid": 5, "matcher": ["Edit"]}',
        '{"level": "prevent", "mark_laid": true, "matcher": ""}',
        '{"level": 7, "mark_laid": 5, "matcher": "", "harness": {}}',
    ],
)
@pytest.mark.parametrize("full_access", [False, True])
def test_a_lost_record_of_the_guard_is_not_taken_for_a_lane_without_one(
    tree,  # noqa: F811
    damage,
    full_access,
):
    """Every launch writes the record, also for a lane that gets no blocking hook. One that is gone
    or damaged proves nothing, even if the guard ran."""
    repo, _wt, _home = tree
    home = prepared(tree)
    ask_guard(home)
    record = home / LH.DIR_NAME / LH.MANIFEST
    record.unlink() if damage is None else record.write_text(damage)
    REG.write(REG.Entry("lane-x", str(repo), master="coord", home=str(home)))
    e = REG.read(repo, "lane-x")
    stops = []
    w = S._GuardWatch(repo, e, full_access, lambda *a: stops.append(a), threading.Event(), 0.05)
    w.event(tool("anything"))
    w._timer.join(10)
    assert REG.read(repo, "lane-x").guard == GD.UNPROVEN
    assert bool(stops) is full_access


def test_the_grace_time_is_the_operators_to_set(tree):  # noqa: F811
    repo, _wt, _home = tree
    assert Config.load(repo).lanes.guard_grace_s == 60
    w = LH.watch(prepared(tree), 300)
    w.event(tool(), 0.0)
    assert w.verdict(299.0) == "" and w.verdict(300.0) == GD.NOT_LOADED


def test_a_run_that_ended_meanwhile_is_not_judged(tree, monkeypatch):  # noqa: F811
    repo, _wt, _home = tree
    home = prepared(tree)
    REG.write(REG.Entry("lane-x", str(repo), master="coord", home=str(home)))
    done = threading.Event()
    done.set()
    w = S._GuardWatch(
        repo, REG.read(repo, "lane-x"), True, lambda *a: pytest.fail("stopped"), done, 0.05
    )
    w.event(tool())
    w._timer.join(10)
    assert REG.read(repo, "lane-x").guard == "" and not IB.pending(repo, "coord")


def test_the_end_of_a_run_waits_for_a_judgement_under_way(tree, monkeypatch):  # noqa: F811
    """The judgement read the entry while the lane ran: it must not write that over the end."""
    repo, _wt, _home = tree
    home = prepared(tree)
    REG.write(REG.Entry("lane-x", str(repo), state=REG.RUNNING, home=str(home)))
    judging, write = threading.Event(), REG.write

    def slow(entry, **kw):
        if entry.guard and entry.state == REG.RUNNING:
            judging.set()
            threading.Event().wait(0.5)
        write(entry, **kw)

    monkeypatch.setattr(REG, "write", slow)
    done = threading.Event()
    w = S._GuardWatch(repo, REG.read(repo, "lane-x"), False, lambda *a: None, done, 0.05)
    w.event(tool())
    assert judging.wait(10)
    monkeypatch.setattr(S.BS, "enforce", lambda *a, **k: NS(outcome="", interrupts=0))
    tee, t = NS(events=lambda _h: iter(())), NS(budget_usd=0)
    cfg = S._load(repo, "")[1]
    S._drain(tee, None, None, cfg, t, None, None, [], w)
    REG.update(repo, "lane-x", state=REG.ENDED, ended_at=1.0)
    w._timer.join(10)
    now = REG.read(repo, "lane-x")
    assert done.is_set() and (now.state, now.ended_at) == (REG.ENDED, 1.0)
    assert now.guard == GD.NOT_LOADED


def test_a_busy_registry_never_keeps_an_unguarded_full_access_lane_running(
    tree,  # noqa: F811
    monkeypatch,
):
    repo, _wt, _home = tree
    home = prepared(tree)
    REG.write(REG.Entry("lane-x", str(repo), master="coord", home=str(home)))

    def busy(*_a):
        raise REG.LockTimeout(repo, 0.0)

    monkeypatch.setattr(REG, "locked", busy)
    stops = []
    e = REG.read(repo, "lane-x")
    w = S._GuardWatch(repo, e, True, lambda *a: stops.append(a), threading.Event(), 0.05)
    w.event(tool())
    w._timer.join(10)
    assert stops and IB.pending(repo, "coord")


@pytest.mark.parametrize("refusal", ["full", "error"])
def test_a_notice_the_inbox_does_not_take_goes_to_the_log(
    tree,  # noqa: F811
    monkeypatch,
    capsys,
    refusal,
):
    repo, _wt, _home = tree
    home = prepared(tree)
    REG.write(REG.Entry("lane-x", str(repo), master="coord", home=str(home)))

    def send(*_a, **_k):
        if refusal == "error":
            raise OSError("the inbox is full")
        return None, "the inbox is full"

    monkeypatch.setattr(IB, "send", send)
    e = REG.read(repo, "lane-x")
    w = S._GuardWatch(repo, e, False, lambda *a: pytest.fail("stopped"), threading.Event(), 0.05)
    w.event(tool())
    w._timer.join(10)
    said = capsys.readouterr().err
    assert "coord was not told (the inbox is full)" in said and "lane-x" in said
    assert REG.read(repo, "lane-x").guard == GD.NOT_LOADED


def test_status_says_that_a_lane_is_not_guarded(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    REG.write(REG.Entry("lane-x", str(repo), item="X-1", guard=GD.NOT_LOADED))
    REG.write(REG.Entry("lane-y", str(repo), item="Y-1", guard=GD.LOADED))
    one = run_cli(repo, "spawn", "status", "lane-x")[1]
    assert "guard not loaded: nothing shows that its guard ran" in one
    rows = run_cli(repo, "spawn", "status")[1].splitlines()
    assert [ln.endswith("NOT GUARDED") for ln in sorted(rows) if ln.startswith("lane-")][:1] == [
        True
    ]
    assert "NOT GUARDED" not in next(ln for ln in rows if ln.startswith("lane-y:"))
    assert json.loads(run_cli(repo, "--json", "spawn", "status", "lane-x")[1])["lane"]["guard"]


# --- the whole supervisor, over the fake agent of tests/test_spawn_run.py ---


@pytest.fixture
def quick_lane(proj, tmp_path):  # noqa: F811
    """A lane whose client edits a file, never calls the hook, and exits 0 at once."""
    _wrapper(tmp_path, hang=False)
    rows = [
        {"type": "system", "subtype": "init", "session_id": "s-1"},
        {"type": "tool", "name": "Edit"},
        {"type": "result", "cost": 0.0},
    ]
    (tmp_path / "recording.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    rules = proj / Config().lanes.stream_rules_dir / "claude.toml"
    rules.write_text(
        rules.read_text() + '\n[[rule]]\nemit = "tool"\nwhen = { path = "type", equals = "tool" }\n'
        'fields = { name = "name" }\n'
    )
    return proj


def test_a_real_run_that_ends_at_once_is_shown_as_not_guarded(quick_lane):
    code, got, raw = run(quick_lane)
    assert code == 0, raw
    lane = got["lane"]["id"]

    def state():
        return spawn(quick_lane, "status", lane)[1]["lane"].get("state")

    wait_until(lambda: state() == "ended", scaled(90))
    assert REG.read(quick_lane, lane).guard == GD.NOT_LOADED
