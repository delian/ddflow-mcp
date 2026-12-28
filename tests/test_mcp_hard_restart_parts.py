"""SU-hard-restart: the parts of the restart, without a live connection.

The whole over a live connection: `test_mcp_hard_restart.py`.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time

import pytest
from hard_restart_support import (
    GOOD,
    KEPT,
    ROOT,
    SAY,
    a_worker,
    gone,
    new_shim,
)

from ddflow.mcpshim import restart as RS
from ddflow.mcpshim import stale as ST
from ddflow.mcpshim import swap as SW
from ddflow.mcpshim.wire import LineInput

pytest_plugins = ("hard_restart_support",)
pytestmark = pytest.mark.skipif(os.name != "posix", reason="a process is replaced in place")


def test_what_is_imported_before_the_files_are_noted_is_as_little_as_can_be():
    code = (
        "import sys, ddflow.mcpshim as m; "
        "print(*[n for n in sys.modules if n.startswith(m.__name__ + '.')])"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, check=True
    )
    names = [n.removeprefix("ddflow.mcpshim.") for n in out.stdout.split()]
    assert names[0] == "early", "before anything else of the package"
    assert set(names) == {"early", "stale", "wire"}


def test_the_line_input_reads_what_a_text_stream_would(pipe):
    r, w = pipe
    text = "a\nbbé\r\n\nlast"
    os.write(w, text.encode())
    os.close(w)
    lines = LineInput(r)
    assert [lines.readline(100) for _ in range(5)] == ["a\n", "bbé\r\n", "\n", "last", ""]


def test_the_line_input_cuts_at_the_limit_in_bytes(pipe):
    r, w = pipe
    os.write(w, b"x" * 10 + b"\nok\n")
    lines = LineInput(r)
    assert [lines.readline(4) for _ in range(4)] == ["xxxx", "xxxx", "xx\n", "ok\n"]


def test_idle_is_called_only_with_nothing_in_hand_and_a_wake_calls_it_again(pipe):
    r, w = pipe
    seen = []
    lines = LineInput(r, lambda: seen.append(bytes(lines.buf)))
    os.write(w, b"a\nb\npart")
    assert [lines.readline(100), lines.readline(100)] == ["a\n", "b\n"]
    assert seen == [b""], "not between two lines that were read together"
    got = []
    t = threading.Thread(target=lambda: got.append(lines.readline(100)))
    t.start()
    lines.wake()
    os.write(w, b"ial\n")
    t.join(10)
    assert got == ["partial\n"] and seen == [b""], "never with half a line in hand"
    t = threading.Thread(target=lambda: got.append(lines.readline(100)))
    t.start()
    end = time.monotonic() + 10
    while len(seen) < 2 and time.monotonic() < end:
        time.sleep(0.01)
    lines.wake()
    while len(seen) < 3 and time.monotonic() < end:
        time.sleep(0.01)
    os.write(w, b"x\n")
    t.join(10)
    assert len(seen) == 3 and got[-1] == "x\n"


def test_idle_is_not_called_in_the_middle_of_a_line_that_was_cut(pipe):
    r, w = pipe
    seen = []
    lines = LineInput(r, lambda: seen.append(1))
    os.write(w, b"xxxx")
    assert lines.readline(4) == "xxxx" and seen == [1]
    os.write(w, b"yy\n")
    assert lines.readline(100) == "yy\n" and seen == [1], "the line had not ended"
    os.write(w, b"next\n")
    assert lines.readline(100) == "next\n" and seen == [1, 1]


def test_off_reads_the_client_as_before(tmp_path, pipe):
    """The one way in for an input of the shim's own is a setting that is on."""
    for mode, own in ((RS.OFF, False), (RS.ON_UPGRADE, True), (RS.AUTO, True)):
        shim = new_shim(tmp_path, hard_restart=mode)
        with os.fdopen(os.dup(pipe[0])) as stdin:
            got = RS.start(shim, None, stdin, io.StringIO())
            assert (got is not stdin) == own and (shim.restart.input is got) == own


def test_a_system_without_exec_in_place_refuses_and_reads_as_before(tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(RS, "in_place", lambda: False)
    shim = new_shim(tmp_path)
    assert RS.start(shim, None, sys.stdin, sys.stdout) is sys.stdin
    shim.restart.request()
    err = capfd.readouterr().err
    assert "cannot replace a process in place" in err and KEPT in err


@pytest.mark.parametrize("data", [{}, {"form": 1}, {"form": 2}, {"form": 1, "announce": []}])
def test_a_state_it_does_not_know_is_not_taken_over(tmp_path, data):
    shim = new_shim(tmp_path)
    was = shim.connection
    with pytest.raises(ValueError):
        shim.restart.adopt(data)
    assert shim.connection == was


def test_the_state_leaves_the_environment_and_garbage_is_no_state():
    env = {RS.STATE_ENV: '{"form":1}', "A": "b"}
    assert RS.take(env) == {"form": 1} and env == {"A": "b"}
    assert RS.take(env) is None
    assert RS.take({RS.STATE_ENV: "nonsense"}) == {}


@pytest.mark.usefixtures("quiet_files")
def test_a_failed_exec_leaves_the_old_shim_serving(tmp_path, monkeypatch, capfd):
    shim = new_shim(tmp_path)
    shim.out = sys.stdout
    r = shim.restart

    def fail(*_a):
        raise OSError("no")

    shim.restart.host = shim.restart.host._replace(replace=fail)
    now = ST.stamp(ST.own_scan(tmp_path))
    r.wanted, r.proved = True, now
    r.replace(now)
    assert not r.wanted and "OSError" in r.refused
    assert shim.spawn_lock.acquire(blocking=False), "nothing is left locked"
    assert KEPT in capfd.readouterr().err


@pytest.mark.parametrize("what", ["call", "answer", "old worker", "swap", "quiet", "cap", "wait"])
def test_each_thing_a_restart_would_lose_holds_it_back(tmp_path, what):
    shim = new_shim(tmp_path)
    r, a = shim.restart, RS.AN.of(shim)
    assert r.busy() == ""
    if what == "call":
        shim.pending[1] = (1, False, "tools/call", None)  # a cancelled one counts too
    elif what == "answer":
        shim._awaiting_client_replies[1] = {1}
    elif what == "old worker":
        shim.retiring.append(object())
    elif what == "swap":
        vars(shim)["swapping"] = True
    else:
        setattr(a, what, threading.Timer(60, print))
    assert r.busy()


@pytest.mark.usefixtures("quiet_files")
def test_what_opens_while_the_worker_drains_puts_the_restart_off(tmp_path, monkeypatch):
    shim = new_shim(tmp_path)
    r, started = shim.restart, []
    shim.restart.host = shim.restart.host._replace(replace=lambda *a: started.append(a))

    class Old:
        digest = "d"

    def retire(s, old):
        s.retiring.remove(old)
        RS.AN.of(s).wait = threading.Timer(60, print)

    monkeypatch.setattr(RS.RT, "retire", retire)
    shim.worker = Old()
    r.wanted = True
    r.replace(ST.stamp(ST.own_scan(tmp_path)))
    assert started == [] and r.wanted, "it is still wanted, and looked at again"


@pytest.mark.parametrize(
    ("code", "why"),
    [
        (GOOD + "R, O = sys.argv[1:]; " + SAY, ""),
        (GOOD + "R, O = 'elsewhere', sys.argv[2]; " + SAY, "another copy"),
        (GOOD + "R, O = sys.argv[1], 'other'; " + SAY, "other code"),
        (GOOD + "R, O = sys.argv[1:]; s['protocol'] = 'x'; " + SAY, "did not take over"),
        (GOOD + "R, O = sys.argv[1:]; " + SAY + "; " + SAY, "did not answer its check"),
        ("print('hello')", "did not answer its check"),
        ("pass", "did not answer its check"),
        ("import time; time.sleep(30)", "in time"),
        ("raise SystemExit(3)", "stopped with 3"),
    ],
)
def test_the_new_shim_must_prove_what_it_is(tmp_path, code, why):
    shim = new_shim(tmp_path, hello_timeout_s=3.0)
    now = ST.stamp(ST.own_scan(tmp_path))
    shim.restart.launch = [sys.executable, "-c", code, str(tmp_path), now]
    said = shim.restart._try(now)
    assert (said == "") if why == "" else (why in said), said


def test_a_state_too_large_for_the_environment_is_not_handed_over(tmp_path):
    shim = new_shim(tmp_path)
    RS.AN.of(shim).subs["x" * RS.MAX_STATE_BYTES] = {"tools": True, "prompts": False}
    shim.restart.launch = ["/nonexistent"]
    assert "too large" in shim.restart._try("")


def test_a_whole_state_of_another_form_is_not_taken_over(tmp_path):
    state = new_shim(tmp_path).restart.state()
    new_shim(tmp_path).restart.adopt(state)
    with pytest.raises(ValueError):
        new_shim(tmp_path).restart.adopt({**state, "form": 2})


@pytest.mark.usefixtures("quiet_files")
def test_a_try_that_dies_still_counts(tmp_path, monkeypatch):
    """Its thread is gone and nothing was proved: without a count it would be tried for ever."""
    shim = new_shim(tmp_path, restart_max=2)
    r, tries = shim.restart, []
    monkeypatch.setattr(r, "try_new", tries.append)
    monkeypatch.setattr(ST, "own_scan", lambda _root: {"new": (1, 1)})
    r.wanted = True
    for _ in range(20):
        if r.idle() is None:
            break
        r.trying and r.trying.join(5)
    assert len(tries) == 2 and not r.wanted


def test_a_new_shim_that_hangs_is_ended(tmp_path):
    from ddflow.mcpshim.child import Check

    pid = tmp_path / "pid"
    code = f"import os,time; open({str(pid)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    check = Check([sys.executable, "-c", code], dict(os.environ))
    assert check.ask("", 3.0) is None
    assert check.proc.poll() is not None and gone(int(pid.read_text()))


def test_a_swap_that_is_not_announced_yet_holds_the_restart_back(tmp_path, monkeypatch):
    """The old worker is gone and the client was not told of the new tools: a restart now would
    hand on the new digest as if it had been."""
    shim = new_shim(tmp_path)
    seen = []

    class New:
        proc = type("P", (), {"pid": 1})()
        digest, dead = "new", False

    old = New()
    monkeypatch.setattr(SW, "_switch", lambda *_a: (old, {"ok": True, "digest_changed": True}))
    monkeypatch.setattr(SW.RT, "retire", lambda *_a: "drained")
    real = SW.AN.Announcer.on_swap

    def on_swap(self, result):
        seen.append(shim.restart.busy())
        return real(self, result)

    monkeypatch.setattr(SW.AN.Announcer, "on_swap", on_swap)
    SW.hot_swap(shim)
    assert seen and seen[0], "idle in the moment before the announcement"
    a = RS.AN.of(shim)
    for t in (a.quiet, a.cap):
        t.cancel()
    a.quiet = a.cap = None
    assert shim.restart.busy() == "", "and free again after it"


def test_a_failed_swap_does_not_hold_the_restart_back_for_ever(tmp_path, monkeypatch):
    shim = new_shim(tmp_path)
    monkeypatch.setattr(SW, "_switch", lambda *_a: (None, {"ok": False, "code": "x"}))
    SW.hot_swap(shim)
    assert shim.restart.busy() == ""


def test_a_refusal_without_a_worker_reaches_the_record(tmp_path):
    """The worker was drained for the exec that then failed: doctor must still hear why."""
    shim = new_shim(tmp_path)
    (tmp_path / "m.py").write_text("1")
    worker = type("W", (), {"src": ST.Source(tmp_path)})()
    ST.record_worker(shim, worker)
    [before] = ST.records(tmp_path)
    shim.worker = None
    shim.restart.refuse("the process could not be replaced (OSError)")
    [after] = ST.records(tmp_path)
    assert "OSError" in after["refused"] and after["stamp"] == before["stamp"]


@pytest.mark.usefixtures("quiet_files")
def test_a_restart_called_off_after_the_drain_still_knows_what_the_client_was_told(
    tmp_path, monkeypatch, asked
):
    shim = new_shim(tmp_path)
    r = shim.restart
    monkeypatch.setattr(RS.RT, "retire", lambda s, old: s.retiring.remove(old))
    shim.restart.host = shim.restart.host._replace(
        replace=lambda *_a: pytest.fail("the code changed since")
    )
    shim.worker, r.wanted = a_worker("told"), True
    RS.new_worker(shim, shim.worker)
    r.replace("another stamp")
    assert shim.worker is None and r.state()["digest"] == "told", "a later restart hands it on"
    RS.new_worker(shim, a_worker("told"))
    assert asked == [], "the same tools: nothing to say"
    RS.new_worker(shim, a_worker("new"))
    assert asked == [1], "other tools, and the client hears of it"


def test_a_worker_that_died_before_the_restart_is_remembered(tmp_path, asked):
    shim = new_shim(tmp_path)
    RS.new_worker(shim, a_worker("told"))
    shim.worker = None  # it crashed: nobody can be asked for its digest any more
    state = shim.restart.state()
    assert state["digest"] == "told"
    for digest, count in (("told", 0), ("new", 1)):
        after = new_shim(tmp_path)
        after.restart.adopt(state)
        RS.new_worker(after, a_worker(digest))
        assert len(asked) == count


def test_a_connection_that_never_had_a_worker_hands_that_on(tmp_path, asked):
    state = json.loads(RS.dumps(new_shim(tmp_path).restart.state()))
    assert state["digest"] is None
    after = new_shim(tmp_path)
    after.restart.adopt(state)
    RS.new_worker(after, a_worker("a"))
    assert asked == [], "its first worker is no change, restarted or not"
    RS.new_worker(after, a_worker("b"))
    assert asked == [1]


def test_a_client_served_from_the_snapshot_is_told_once_after_a_restart(tmp_path, asked):
    """Its lists came from a file, and that file's digest is of one tier while a worker's is of
    all: nobody can say whether they are still right, so the client is asked to list again."""
    shim = new_shim(tmp_path)
    shim.snapshot = {"digest": "of one tier", "tools": [], "prompts": []}
    shim.out = io.StringIO()
    shim.route({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert json.loads(shim.out.getvalue())["result"]["tools"] == [], "no worker was started"
    for before in ([], [a_worker("the first worker is no news")]):
        for w in before:
            RS.new_worker(shim, w)
        assert asked == [], "without a restart nothing changes"
        after = new_shim(tmp_path)
        after.restart.adopt(json.loads(RS.dumps(shim.restart.state())))
        RS.new_worker(after, a_worker("the first worker is no news"))
        assert asked == [1]
        RS.new_worker(after, a_worker("the first worker is no news"))
        assert asked == [1], "once: from here on the digests can be compared"
        asked.clear()


def test_the_first_worker_of_a_connection_is_no_change_and_a_swap_tells_for_itself(tmp_path, asked):
    shim = new_shim(tmp_path)
    RS.new_worker(shim, a_worker("a"))
    assert asked == [], "the client was told nothing before"
    RS.new_worker(shim, a_worker("b"), swapped=True)
    assert asked == [], "`hot_swap` announces its own change, once"
    assert shim.restart.state()["digest"] == "b"


def test_no_thread_for_the_early_worker_does_not_end_the_connection(
    tmp_path, pipe, monkeypatch, capfd
):
    old = new_shim(tmp_path)
    RS.new_worker(old, a_worker("told"))
    shim = new_shim(tmp_path)

    class NoThread(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(RS.threading, "Thread", NoThread)
    stdin = os.fdopen(os.dup(pipe[0]))
    try:
        got = RS.start(shim, old.restart.state(), stdin, io.StringIO())
    finally:
        stdin.close()
    assert got is shim.restart.input is not None
    assert "the next call starts one" in capfd.readouterr().err


def test_the_early_worker_starts_when_everything_it_may_need_is_there(tmp_path, pipe, monkeypatch):
    """It looks at the shim's code and may announce at once: with no input armed its request was
    refused as "off" and never made again, with no output its announcement was lost."""
    old = new_shim(tmp_path)
    RS.new_worker(old, a_worker("told"))
    state = {**old.restart.state(), "form": RS.FORM}
    shim = new_shim(tmp_path)
    monkeypatch.setattr(ST, "own_scan", lambda _root: {"changed since": (1, 1)})
    out, seen = io.StringIO(), []

    def ensure_worker():
        seen.append((shim.out is out, shim.restart.input is not None))
        RS.new_worker(shim, type("W", (), {"digest": "told"})())

    monkeypatch.setattr(shim, "ensure_worker", ensure_worker)

    class AtOnce(threading.Thread):
        def start(self):
            self.run()

    monkeypatch.setattr(RS.threading, "Thread", AtOnce)
    stdin = os.fdopen(os.dup(pipe[0]))
    try:
        got = RS.start(shim, state, stdin, out)
    finally:
        stdin.close()
    assert seen == [(True, True)]
    assert got is shim.restart.input and shim.restart.wanted, "the request is kept"


def test_a_client_served_from_the_snapshot_gets_its_worker_early_too(tmp_path, pipe, monkeypatch):
    old, shim, started = new_shim(tmp_path), new_shim(tmp_path), threading.Event()
    old.snapshot = {"tools": [], "prompts": []}
    monkeypatch.setattr(shim, "ensure_worker", started.set)
    stdin = os.fdopen(os.dup(pipe[0]))
    try:
        RS.start(shim, old.restart.state(), stdin, io.StringIO())
    finally:
        stdin.close()
    assert started.wait(10), "else it hears of a change only at its next call"


@pytest.mark.parametrize("where", ["start_try", "busy", "replace"])
@pytest.mark.usefixtures("quiet_files")
def test_an_error_in_the_restart_never_ends_the_connection(tmp_path, pipe, monkeypatch, where):
    """No thread to be had, for one: the reader must go on as if no restart had been asked for."""
    shim = new_shim(tmp_path)
    r = shim.restart
    monkeypatch.setattr(ST, "own_scan", lambda _root: {"new": (1, 1)})
    if where != "start_try":
        r.proved = ST.stamp({"new": (1, 1)})

    def fail(*_a):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(r, where, fail)
    r.wanted = True
    r.input = LineInput(pipe[0], r.idle)
    os.write(pipe[1], b"next\n")
    assert r.input.readline(100) == "next\n"
    assert not r.wanted and "RuntimeError" in r.refused


@pytest.mark.usefixtures("quiet_files")
def test_a_check_that_got_no_thread_does_not_spoil_the_end(tmp_path, monkeypatch):
    """A thread that never started cannot be waited for: the end stopped there, and the workers
    were left behind."""
    shim, reaped = new_shim(tmp_path), []
    monkeypatch.setattr(ST, "own_scan", lambda _root: {"new": (1, 1)})

    class NoThread(threading.Thread):
        def start(self):
            raise RuntimeError("can't start new thread")

    shim.restart.wanted = True
    with monkeypatch.context() as m:
        m.setattr(RS.threading, "Thread", NoThread)
        assert shim.restart.idle() is None
    assert "RuntimeError" in shim.restart.refused
    worker = a_worker("d")
    worker.dead, worker.send = True, lambda _frame: False
    worker.kill = worker.reap = lambda *_a, **_k: reaped.append(1)
    shim.worker = worker
    shim.shutdown()
    assert reaped, "the worker is collected"


def test_a_reason_is_gone_once_a_try_succeeds(tmp_path, monkeypatch):
    shim = new_shim(tmp_path)
    r = shim.restart
    monkeypatch.setattr(r, "_try", lambda _now: "the new shim stopped with SyntaxError")
    r.try_new("a")
    assert "SyntaxError" in r.refused and r.proved == ""
    monkeypatch.setattr(r, "_try", lambda _now: "")
    r.try_new("b")
    assert r.proved == "b" and r.refused == ""


@pytest.mark.parametrize("hours", [-1, 1])
def test_a_file_just_written_is_not_settled_whatever_time_it_carries(tmp_path, hours):
    """An archive or a copy may set the modification time; the time of the change is the kernel's."""
    (tmp_path / "mcpshim").mkdir()
    path = tmp_path / "mcpshim" / "shim.py"
    path.write_text("S = 1")
    then = time.time() + hours * 3600
    os.utime(path, (then, then))
    assert not ST.own_settled(tmp_path)


def test_a_file_time_in_the_future_does_not_put_the_restart_off_for_ever(tmp_path, monkeypatch):
    (tmp_path / "mcpshim").mkdir()
    (tmp_path / "mcpshim" / "shim.py").write_text("S = 1")
    assert not ST.own_settled(tmp_path)
    now = time.time_ns()
    monkeypatch.setattr(ST.time, "time_ns", lambda: now + 2 * ST.SETTLE_NS)
    assert ST.own_settled(tmp_path)
    monkeypatch.setattr(ST.time, "time_ns", lambda: now - 10 * ST.SETTLE_NS)
    assert ST.own_settled(tmp_path), "the clock was set back"
    assert ST.own_settled(tmp_path / "missing")


@pytest.mark.parametrize("removed", ["mcpshim/old.py", "__init__.py"])
def test_a_file_just_removed_is_not_settled_either(tmp_path, monkeypatch, removed):
    """An upgrade may remove a module first and write the others after it: the files that are
    left look old, only the directory shows that somebody is at work."""
    (tmp_path / "mcpshim").mkdir()
    kept = tmp_path / "mcpshim" / "shim.py"
    for path in (kept, tmp_path / removed):
        path.write_text("S = 1")
    time.sleep(0.1)
    (tmp_path / removed).unlink()
    now = kept.stat().st_ctime_ns + ST.SETTLE_NS
    monkeypatch.setattr(ST.time, "time_ns", lambda: now)
    assert not ST.own_settled(tmp_path)
    monkeypatch.setattr(ST.time, "time_ns", lambda: now + ST.SETTLE_NS)
    assert ST.own_settled(tmp_path)


def test_a_check_that_starts_as_the_client_leaves_is_ended_too(tmp_path):
    shim = new_shim(tmp_path)
    r = shim.restart
    r.launch = [sys.executable, "-c", "import time; time.sleep(300)"]
    r.close()
    started = time.monotonic()
    r.try_new("x")
    assert time.monotonic() - started < 10 and r.proved == ""
    r.close()  # and again does no harm


@pytest.mark.usefixtures("quiet_files")
def test_a_version_that_failed_for_good_is_not_asked_for_again(tmp_path, monkeypatch, capfd):
    """With the worker swap off the shim looks at its code again and again: one refusal is enough."""
    shim = new_shim(tmp_path, restart_max=2)
    r = shim.restart
    r.input = type("In", (), {"wake": lambda self: None})()
    code = {"new": (1, 1)}
    monkeypatch.setattr(ST, "own_scan", lambda _root: dict(code))
    monkeypatch.setattr(r, "_try", lambda _now: "the new shim stopped with SyntaxError")
    for _ in range(5):
        ST.note_own(shim)
        for _ in range(20):
            if r.idle() is None:
                break
            r.trying and r.trying.join(5)
    err = capfd.readouterr().err
    assert err.count("the old shim keeps serving") == 1 and err.count("SyntaxError") == 3
    code["new"] = (2, 2)
    ST.note_own(shim)
    assert r.wanted, "another version is another matter"


def test_an_undisturbed_start_finds_nothing_changed():
    """Or `auto` would restart for ever."""
    code = "import ddflow.mcpshim as m; from ddflow.mcpshim import stale as s; print(m.BEFORE != {}, m.STARTED_ON == s.own_scan(s.package_root()))"
    for args in (["-c", code], ["-P", "-c", code]):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        out = subprocess.run(
            [sys.executable, *args], capture_output=True, text=True, cwd=ROOT, env=env, check=True
        )
        assert out.stdout.split() == ["True", "True"]


def test_auto_on_a_system_that_cannot_says_so_once_and_promises_nothing(
    tmp_path, monkeypatch, capfd
):
    monkeypatch.setattr(RS, "in_place", lambda: False)
    shim = new_shim(tmp_path)
    RS.start(shim, None, sys.stdin, sys.stdout)
    monkeypatch.setattr(ST, "own_scan", lambda _root: {"new": (1, 1)})
    for _ in range(4):
        assert ST.note_own(shim)
    err = capfd.readouterr().err
    assert err.count("ddflow-mcp-shim:") == 1 and KEPT in err and "restarts itself" not in err
    (tmp_path / "m.py").write_text("1")
    ST.record_worker(shim, type("W", (), {"src": ST.Source(tmp_path)})())
    assert "in place" in ST.records(tmp_path)[0]["refused"], "and doctor hears why"


def test_the_record_is_written_by_one_thread_at_a_time(tmp_path, monkeypatch):
    """A swap registers its worker while the reader says why no restart was done."""
    shim = new_shim(tmp_path)
    (tmp_path / "m.py").write_text("1")
    worker = type("W", (), {"src": ST.Source(tmp_path)})()
    inside, most, last = [], [], []

    def record(_repo, _root, _files, _swap, _own, refused, _may, _connection):
        inside.append(1)
        most.append(len(inside))
        time.sleep(0.05)
        last.append(refused)
        inside.pop()

    monkeypatch.setattr(ST, "record", record)
    threads = [threading.Thread(target=ST.record_worker, args=(shim, worker)) for _ in range(4)]
    for t in threads:
        t.start()
    shim.restart.refuse("a reason")
    for t in threads:
        t.join(10)
    assert max(most) == 1 and last[-1] == "a reason", "what is written last is what is true last"
