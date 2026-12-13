"""The lane pty supervisor (RS-pty-supervisor): a ddflow-owned daemon that owns a lane's pty.

Real processes throughout: a fake child (a small Python script) on a real pty, a real supervisor
started the way production starts it (detached, double-forked), and fake clients that speak the
real socket protocol. What they pin: output is logged with gapless sequence numbers while nobody
is attached, a reattach sees the tail, a second writer is refused, the exit code is recorded, the
lane outlives the process that launched it, a stale owner is fenced, and everything is bounded.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from ddflow.adapters import pty as PT
from ddflow.config import Config
from ddflow.services import lane_iolog as IO
from ddflow.services.ptysup import client as CL
from ddflow.services.ptysup import launch as LA
from ddflow.services.ptysup import spec as SP
from ddflow.services.ptysup import wire as W

pytestmark = pytest.mark.skipif(not PT.supported(), reason="needs POSIX ptys")


def configured(repo: Path, extra: str = "") -> Config:
    """The repo's config with the supervisor launched in a plain session (no systemd scope) unless asked."""
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[lanes]\njob_unit = "off"\n\n[pty_sup]\nexit_linger_s = 0.0\nidle_flush_s = 0.1\n' + extra
    )
    return Config.load(repo)


def child(tmp_path: Path, body: str) -> list[str]:
    script = tmp_path / "child.py"
    script.write_text("import sys, time, os\n" + textwrap.dedent(body))
    return [sys.executable, "-u", str(script)]


# liveness only: a stop took 17 s at load 120
def until(pred, what: str, timeout: float = 60.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = pred()
        if got:
            return got
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def frames(work: Path) -> list[dict]:
    """The frames written so far. A last line with no newline is still being written: the next
    read has it. A rotation may move the file away between two looks."""
    try:
        text = (work / IO.FILE).read_text()
    except FileNotFoundError:
        return []
    lines = text.split("\n")[:-1]
    return [json.loads(x) for x in lines if x.strip()]


def text_out(work: Path) -> str:
    return "".join(f["data"] + "\n" for f in frames(work) if f["dir"] == "out")


def started(repo, cfg, tmp_path, body, lane="lane-a", **kw):
    got = LA.start(repo, cfg, lane, child(tmp_path, body), **kw)
    assert got.ok, got.reason
    assert got.work is not None
    return got.work


def test_frames_leaves_the_line_still_being_written_to_the_next_read(tmp_path):
    """The supervisor appends while a test reads: a torn last line is not a frame yet
    (B20580b2b59). A damaged line that IS complete still fails."""
    log = tmp_path / IO.FILE
    log.write_text('{"dir": "out", "data": "a"}\n{"dir": "o')
    assert [f["data"] for f in frames(tmp_path)] == ["a"]
    log.write_text('{"dir": "o\n')
    with pytest.raises(json.JSONDecodeError):
        frames(tmp_path)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        raise  # procfs is unavailable or hides this still-live process


@pytest.fixture(autouse=True)
def reap(request, tmp_path):
    """A test that leaves a supervisor behind must not leave it running: stop every one it started.

    It asks for ``tmp_path`` only to be torn down BEFORE it: a passing test's ``tmp_path`` is
    removed at teardown (tmp_path_retention_policy = "failed"), and with it the state file that
    names the supervisor to stop (Bpty-reap-teardown-order)."""
    seen: list[Path] = []
    request.node.work_dirs = seen
    yield
    removed = []  # reported after the loop: one missing directory must not leave the rest running
    for work in seen:
        if not work.exists():
            removed.append(str(work))
            continue
        st = SP.read_state(work) or {}
        pid = int(st.get("supervisor_pid") or 0)
        if pid and SP.supervisor_alive(st):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                continue
            until(lambda p=pid: not alive(p), "supervisor to end")
    assert not removed, f"reap ran after {removed} was removed: supervisor not stopped"


@pytest.fixture
def start(repo, tmp_path, request):
    cfg = configured(repo)

    def go(body, lane="lane-a", **kw):
        work = started(repo, cfg, tmp_path, body, lane, **kw)
        request.node.work_dirs.append(work)
        return work

    go.cfg = cfg
    return go


@pytest.mark.parametrize("error", [FileNotFoundError(), ProcessLookupError()])
def test_b2a16e34510_alive_treats_proc_stat_disappearing_as_exit(monkeypatch, error):
    """A successful kill probe does not keep /proc alive until the stat read starts."""
    pid = os.getpid()
    assert alive(pid)

    probes = 0

    def exited_before_second_probe(_pid, _signal):
        nonlocal probes
        probes += 1
        if probes == 2:
            raise ProcessLookupError

    monkeypatch.setattr(os, "kill", exited_before_second_probe)

    def disappear(_path):
        raise error

    monkeypatch.setattr(Path, "read_text", disappear)
    assert not alive(pid)


def test_b2a16e34510_alive_does_not_hide_an_unreadable_live_process(monkeypatch):
    """A missing procfs entry is not an exit when the process still answers kill(0)."""
    monkeypatch.setattr(os, "kill", lambda _pid, _signal: None)

    def no_procfs_entry(_path):
        raise FileNotFoundError

    monkeypatch.setattr(Path, "read_text", no_procfs_entry)
    with pytest.raises(FileNotFoundError):
        alive(os.getpid())


def test_b2a16e34510_alive_does_not_hide_other_stat_errors(monkeypatch):
    """Only a process that vanished is dead; an unreadable live process remains an error."""
    monkeypatch.setattr(os, "kill", lambda _pid, _signal: None)

    def denied(_path):
        raise PermissionError()

    monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(PermissionError):
        alive(os.getpid())


# -- the protocol -------------------------------------------------------------------------------


def test_the_decoder_yields_whole_packets_and_refuses_a_bad_length_or_type():
    dec = W.Decoder(16)
    data = W.pack(W.INPUT, b"abc") + W.pack(W.OUTPUT, b"xy")
    assert dec.feed(data[:4]) == []  # a partial header or body waits
    assert dec.feed(data[4:]) == [(W.INPUT, b"abc"), (W.OUTPUT, b"xy")]
    with pytest.raises(W.WireError, match="over the 16 byte cap"):
        W.Decoder(16).feed(W.pack(W.INPUT, b"x" * 17))
    with pytest.raises(W.WireError, match="unknown packet type"):
        W.Decoder(16).feed(b"?\x00\x00\x00\x00")


# -- the headline behaviours --------------------------------------------------------------------

LINES = """
for i in range(5):
    print("line", i)
time.sleep(30)
"""


def test_output_is_logged_with_sequence_numbers_while_nobody_is_attached(start):
    work = start(LINES)
    until(lambda: "line 4" in text_out(work), "the five lines in the io log")
    got = frames(work)
    assert [f["seq"] for f in got] == list(range(1, len(got) + 1))  # gapless
    assert got[0]["kind"] == "start"
    assert IO.verify(work).ok  # the hash chain is intact
    assert all(f["kind"] == "pty" for f in got if f["dir"] == "out")


def test_a_reattach_sees_the_tail_the_lane_said_while_it_was_away(start):
    work = start(LINES)
    until(lambda: "line 4" in text_out(work), "output")
    got = CL.tail(SP.socket_path(work), CL.Hello(name="viewer"), 4096, 5)
    assert got.ok, got.reason
    assert b"line 0" in got.output and b"line 4" in got.output


def test_a_second_writer_is_refused_and_a_reader_is_not(start):
    work = start(LINES)
    sock = SP.socket_path(work)
    link = CL.connect(sock, 5)
    assert not isinstance(link, str)
    first = CL._hello(link, CL.Hello(mode="rw", name="first"), 5)
    assert first.ok, first.reason
    second = CL.send(sock, CL.Hello(name="second"), b"x", 5)
    assert not second.ok and "writer lease is held by first" in second.reason
    reader = CL.tail(sock, CL.Hello(name="reader"), 100, 5)
    assert reader.ok  # read-only attach is always possible
    st = CL.status(sock, 5).status
    assert st["writer"] == "first"
    link.close()
    until(lambda: not CL.status(sock, 5).status.get("writer"), "the lease to free on disconnect")
    assert CL.send(sock, CL.Hello(name="third"), b"y", 5).ok


def test_the_exit_code_is_recorded_in_the_log_and_the_state_file(start):
    work = start("print('done'); sys.exit(3)")
    st = until(
        lambda: (s := SP.read_state(work)) and s["status"] == "exited" and s,
        "the exit in state.json",
    )
    assert st["exit_code"] == 3 and st["signal"] == 0
    last = frames(work)[-1]
    assert last["kind"] == "exit" and last["data"].startswith("exit 3")
    assert IO.verify(work).ok
    until(lambda: not alive(st["supervisor_pid"]), "the supervisor to end with its lane")
    assert not SP.socket_path(work).exists()


def test_a_signal_death_is_recorded_as_a_signal_not_a_code(start):
    work = start("os.kill(os.getpid(), 9)")
    st = until(lambda: (s := SP.read_state(work)) and s["status"] == "exited" and s, "exit")
    assert st["exit_code"] is None and st["signal"] == 9


def test_the_lane_outlives_the_process_that_launched_it(repo, tmp_path, request):
    configured(repo)
    launcher = tmp_path / "launcher.py"
    body = child(tmp_path, LINES)
    launcher.write_text(
        textwrap.dedent(
            f"""
            import sys, time
            sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})
            from pathlib import Path
            from ddflow.config import Config
            from ddflow.services.ptysup import launch
            repo = Path({str(repo)!r})
            got = launch.start(repo, Config.load(repo), "lane-a", {body!r})
            print(got.ok, got.reason, flush=True)
            time.sleep(60)
            """
        )
    )
    ctl = subprocess.Popen(
        [sys.executable, str(launcher)], stdout=subprocess.PIPE, text=True, start_new_session=True
    )
    assert ctl.stdout.readline().startswith("True"), "the launcher did not start the lane"
    work = repo / ".ddflow" / "local" / "work" / "lane-a"
    request.node.work_dirs.append(work)
    st = SP.read_state(work)
    os.killpg(ctl.pid, signal.SIGKILL)  # the control agent dies, hard
    ctl.wait()
    time.sleep(0.3)
    assert alive(st["supervisor_pid"]) and alive(st["child_pid"])
    again = CL.status(SP.socket_path(work), 5)
    assert again.ok and again.status["state"] == "running"
    until(lambda: "line 4" in text_out(work), "output")


# -- ownership ----------------------------------------------------------------------------------


def test_a_stale_epoch_is_refused_and_an_adoption_fences_the_old_owner(start):
    work = start(LINES, owner="old-session", epoch=1)
    sock = SP.socket_path(work)
    old = CL.connect(sock, 5)
    assert CL._hello(old, CL.Hello(mode="rw", owner="old-session", epoch=1, name="old"), 5).ok
    # the adopter's writer hello (epoch 2) raises the floor, evicts the old writer and takes the lease
    assert CL.send(sock, CL.Hello(owner="new-session", epoch=2, name="new"), b"", 5).ok
    told = []
    while (pk := old.packet(5)) is not None:  # the old writer is told why, then disconnected
        told.append(pk)
    assert any(k == W.REFUSE and b"fenced" in body for k, body in told)
    late = CL.send(sock, CL.Hello(owner="old-session", epoch=1, name="old-again"), b"x", 5)
    assert not late.ok and "stale epoch" in late.reason
    assert CL.status(sock, 5).status["epoch"] == 2
    assert CL.send(sock, CL.Hello(owner="new-session", epoch=2, name="new"), b"ok\n", 5).ok
    marks = [f["data"] for f in frames(work) if f["kind"] == "marker"]
    assert any("owner floor raised from epoch 1" in m for m in marks)


def test_another_owner_at_the_same_epoch_is_refused(start):
    work = start(LINES, owner="alice", epoch=3)
    got = CL.tail(SP.socket_path(work), CL.Hello(owner="mallory", epoch=3), 10, 5)
    assert not got.ok and "not the owner at epoch 3" in got.reason


def test_a_caller_with_no_owner_known_is_not_judged(start):
    work = start(LINES, owner="alice", epoch=3)
    assert CL.tail(SP.socket_path(work), CL.Hello(), 10, 5).ok  # a person at a shell


# -- input and secrets --------------------------------------------------------------------------

ECHO = "for line in sys.stdin:\n    print('got', line.strip(), flush=True)\n"


def test_sent_text_reaches_the_lane(start):
    work = start(ECHO)
    sock = SP.socket_path(work)
    assert CL.send(sock, CL.Hello(name="agent"), b"hello lane\n", 5).ok
    until(lambda: "got hello lane" in text_out(work), "the echo")


def test_input_is_not_logged_by_default_only_counted(start):
    work = start(ECHO)
    sock = SP.socket_path(work)
    CL.send(sock, CL.Hello(name="agent"), b"hunter2-password\n", 5)
    until(lambda: "got hunter2-password" in text_out(work), "echo")  # the lane's own echo is output
    assert not [f for f in frames(work) if f["dir"] == "in"]
    assert CL.status(sock, 5).status["in_bytes"] == len(b"hunter2-password\n")


def test_input_is_logged_redacted_when_the_knob_is_on(repo, tmp_path, request):
    cfg = configured(repo, "log_input = true\n")
    work = started(repo, cfg, tmp_path, ECHO)
    request.node.work_dirs.append(work)
    key = "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
    CL.send(SP.socket_path(work), CL.Hello(name="agent"), f"key {key}\n".encode(), 5)
    until(lambda: any(f["dir"] == "in" for f in frames(work)), "an in frame")
    raw = (work / IO.FILE).read_text()
    assert key not in raw


def test_a_secret_the_launcher_injected_is_redacted_in_the_log(
    repo, tmp_path, request, monkeypatch
):
    cfg = configured(repo)
    monkeypatch.setenv("LANE_TEST_SECRET", "zz-injected-secret-value-123")
    work = started(
        repo,
        cfg,
        tmp_path,
        "print('token', os.environ['LANE_TEST_SECRET'])\ntime.sleep(30)",
        env_names=["LANE_TEST_SECRET"],
        secret_names=["LANE_TEST_SECRET"],
    )
    request.node.work_dirs.append(work)
    until(lambda: "token" in text_out(work), "the line")
    raw = (work / IO.FILE).read_text()
    assert "zz-injected-secret-value-123" not in raw and "[REDACTED]" in raw


# -- never blocked, always bounded --------------------------------------------------------------

FLOOD = """
chunk = "x" * 1000
for i in range(4000):
    print(chunk)
print("flood done", flush=True)
time.sleep(30)
"""


#: Holds the child's output until the test says so (`touch`), for at most 60 s.
WAIT_FOR_GO = """
for _ in range(1200):
    if os.path.exists({go!r}):
        break
    time.sleep(0.05)
else:
    sys.exit("never told to go")
"""


@pytest.mark.parametrize("attach_delay_s", [0.0, 3.0], ids=["prompt", "late-attach"])
def test_a_client_that_never_reads_cannot_block_the_lane_and_is_dropped(
    repo, tmp_path, request, attach_delay_s
):
    cfg = configured(repo, "client_buffer_bytes = 65536\n")
    go = tmp_path / "attached"
    work = started(repo, cfg, tmp_path, WAIT_FOR_GO.format(go=str(go)) + FLOOD)
    request.node.work_dirs.append(work)
    sock = SP.socket_path(work)
    time.sleep(attach_delay_s)  # a loaded host attaches late
    link = CL.connect(sock, 5)
    assert CL._hello(
        link, CL.Hello(name="deaf", replay=0), 5
    ).ok  # attached, then never reads again
    go.touch()  # the flood starts only now, however late the attach was
    until(
        lambda: "flood done" in text_out(work), "the lane to finish writing despite the deaf client"
    )
    assert CL.status(sock, 5).status["clients"] == []
    link.close()


def flood_complete(work: Path) -> bool:
    path = work / IO.FILE
    if not path.exists():
        return False
    try:
        return "flood done" in path.read_text()
    except FileNotFoundError:
        return False


def assert_log_caps(sizes: list[int]) -> None:
    assert len(sizes) <= 2 and all(s <= 65536 + 9000 for s in sizes)


def test_b6d40b5c666_rotation_during_flood_readiness_is_not_an_error(monkeypatch, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    path = work / IO.FILE
    path.write_text("flood done\n")
    assert flood_complete(work)

    path.write_text("still flooding\n")
    rotated = work / "io.jsonl.rotated"
    real_read_text = Path.read_text

    def rotate_before_read(self: Path, *args, **kwargs):
        if self == path:
            self.rename(rotated)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", rotate_before_read)
    assert not flood_complete(work)
    assert rotated.read_text() == "still flooding\n"
    assert not path.exists()

    monkeypatch.setattr(Path, "read_text", real_read_text)
    path.write_text("flood done\n")
    assert flood_complete(work)


def test_log_cap_assertion_rejects_a_genuine_overflow():
    for size in (65536 + 9001, 2 * 65536 + 9000, 10 * 65536):
        with pytest.raises(AssertionError):
            assert_log_caps([size])


def test_the_log_stays_inside_its_caps_under_a_flood(repo, tmp_path, request):
    (repo / ".ddflow").mkdir(exist_ok=True)
    cfg = configured(repo)
    (repo / ".ddflow" / "config.toml").write_text(
        '[lanes]\njob_unit = "off"\n[pty_sup]\nexit_linger_s = 0.0\n[lane_io]\nmax_bytes = 65536\nmax_segments = 2\nanchor_interval_s = 0\n'
    )
    cfg = Config.load(repo)
    work = started(repo, cfg, tmp_path, FLOOD)
    request.node.work_dirs.append(work)
    until(lambda: flood_complete(work), "flood", 30)
    sizes = [p.stat().st_size for p in IO.segment_paths(work)]
    assert_log_caps(sizes)
    assert any(f["kind"] == "truncated" for f in frames(work)) or len(sizes) == 2


def test_a_client_that_breaks_the_framing_is_disconnected_and_the_lane_is_unaffected(start):
    work = start(LINES)
    sock = SP.socket_path(work)
    raw = PT.connect_unix(sock, 5)
    raw.sendall(b"H\xff\xff\xff\xff")  # a packet length far past max_packet_bytes
    raw.settimeout(5)
    try:
        closed = raw.recv(4096) == b""
    except ConnectionResetError:
        closed = True
    assert closed
    raw.close()
    assert CL.status(sock, 5).status["state"] == "running"


def test_a_connection_that_never_says_hello_is_dropped(repo, tmp_path, request):
    cfg = configured(repo, "hello_timeout_s = 0.3\n")
    work = started(repo, cfg, tmp_path, LINES)
    request.node.work_dirs.append(work)
    raw = PT.connect_unix(SP.socket_path(work), 5)
    raw.settimeout(5)
    assert raw.recv(10) == b""  # the supervisor closed it
    raw.close()


def test_the_client_cap_is_enforced_with_a_reason(repo, tmp_path, request):
    cfg = configured(repo, "max_clients = 2\n")
    work = started(repo, cfg, tmp_path, LINES)
    request.node.work_dirs.append(work)
    sock = SP.socket_path(work)
    held = [CL.connect(sock, 5) for _ in range(2)]
    for h in held:
        assert CL._hello(h, CL.Hello(), 5).ok
    third = CL.tail(sock, CL.Hello(), 10, 5)
    assert not third.ok and "the cap" in third.reason
    for h in held:
        h.close()


# -- placement and permissions ------------------------------------------------------------------


def test_the_socket_is_private_and_lives_in_the_durable_work_dir_not_tmp(start, repo):
    work = start(LINES)
    sock = SP.socket_path(work)
    assert str(sock).startswith(str(repo / ".ddflow" / "local" / "work"))
    assert "/.ddflow/local/work/lane-a/pty/" in str(sock)
    assert stat.S_IMODE(sock.stat().st_mode) == 0o600
    assert stat.S_IMODE(sock.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE((sock.parent / SP.STATE).stat().st_mode) == 0o600
    spec_text = (sock.parent / SP.SPEC).read_text()
    assert "argv" in spec_text


def test_a_long_repository_path_still_binds(tmp_path):
    deep = tmp_path / ("d" * 60) / ("e" * 60)
    deep.mkdir(parents=True)
    path = deep / "pty.sock"
    srv = PT.listen_unix(path)
    cli = PT.connect_unix(path, 2)
    cli.close()
    srv.close()


# -- stopping and signals -----------------------------------------------------------------------

DEAF = """
import signal
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("ready", flush=True)
time.sleep(60)
"""


def test_stop_asks_then_kills_after_the_grace_and_records_the_exit(repo, tmp_path, request):
    cfg = configured(repo, "stop_grace_s = 0.5\n")
    work = started(repo, cfg, tmp_path, DEAF)
    request.node.work_dirs.append(work)
    until(lambda: "ready" in text_out(work), "ready")
    sock = SP.socket_path(work)
    assert CL.signal_lane(sock, CL.Hello(name="op"), "STOP", 5).ok
    st = until(lambda: (s := SP.read_state(work)) and s["status"] == "exited" and s, "the exit", 20)
    assert st["signal"] == 9
    marks = " ".join(f["data"] for f in frames(work) if f["kind"] == "marker")
    assert "stop requested" in marks and "SIGKILL" in marks


def test_an_unknown_signal_is_refused_with_the_vocabulary(start):
    work = start(LINES)
    got = CL.signal_lane(SP.socket_path(work), CL.Hello(), "SEGV", 5)
    assert not got.ok and "STOP" in got.reason


def test_a_supervisor_sigterm_stops_the_lane_and_leaves_no_zombie(start):
    work = start(LINES)
    st = SP.read_state(work)
    os.kill(st["supervisor_pid"], signal.SIGTERM)
    until(lambda: not alive(st["supervisor_pid"]), "the supervisor to end")
    assert not alive(st["child_pid"])  # the lane never outlives its supervisor
    assert SP.read_state(work)["status"] == "exited"


# -- starting -----------------------------------------------------------------------------------


def test_a_second_start_of_a_running_lane_is_refused(start, repo, tmp_path):
    start(LINES)
    again = LA.start(repo, start.cfg, "lane-a", child(tmp_path, LINES))
    assert not again.ok and "already has a running pty supervisor" in again.reason


def test_the_knob_off_refuses_a_start(repo, tmp_path):
    cfg = configured(repo, "enabled = false\n")
    got = LA.start(repo, cfg, "lane-a", ["true"])
    assert not got.ok and "enabled is false" in got.reason


def test_a_command_that_cannot_run_is_reported_with_the_reason(repo, tmp_path):
    cfg = configured(repo)
    got = LA.start(repo, cfg, "lane-a", ["/nonexistent/program-xyz"])
    assert not got.ok and "failed to start" in got.reason


def test_a_bad_lane_name_is_refused(repo):
    cfg = configured(repo)
    got = LA.start(repo, cfg, "../escape", ["true"])
    assert not got.ok


def test_the_unit_plan_names_a_scope_of_its_own(repo, monkeypatch):
    from ddflow.services.lanes import unit as UNIT

    cfg = Config.load(repo)
    cfg.lanes.job_unit = "auto"
    monkeypatch.setattr(UNIT, "systemd_available", lambda: True)
    monkeypatch.setattr(UNIT, "_loaded", lambda name: False)
    plan = UNIT.plan(cfg, owner="o", item="lane-a")
    assert plan.unit.startswith("ddflow-job-") and "--scope" in plan.argv and "--user" in plan.argv


# -- the terminal: size, redraw and an interactive attach ---------------------------------------

WINCH = """
import signal
def on_winch(*_):
    print("winch", os.get_terminal_size().lines, "x", os.get_terminal_size().columns, flush=True)
signal.signal(signal.SIGWINCH, on_winch)
print("ready", flush=True)
while True:
    time.sleep(1)
"""


def test_a_writer_attach_sets_the_terminal_size_and_asks_for_a_redraw(start):
    work = start(WINCH)
    until(lambda: "ready" in text_out(work), "ready")
    sock = SP.socket_path(work)
    link = CL.connect(sock, 5)
    assert CL._hello(link, CL.Hello(mode="rw", rows=31, cols=101, name="tty"), 5).ok
    until(lambda: "winch 31 x 101" in text_out(work), "the lane to see the new size and SIGWINCH")
    link.close()
    assert CL.redraw(sock, CL.Hello(name="op"), 5).ok
    until(
        lambda: text_out(work).count("winch 31 x 101") >= 2, "a second SIGWINCH from the redraw act"
    )


def test_an_interactive_attach_pumps_both_ways_and_the_detach_key_ends_it(start):
    import threading

    work = start(ECHO)
    sock = SP.socket_path(work)
    user_master, user_tty = (
        os.openpty()
    )  # the person's terminal: we are the person on the master side
    PT.set_nonblocking(user_master)
    seen = bytearray()
    done = threading.Event()

    def watch():
        while not done.is_set():
            data = PT.read_nb(user_master, 4096)
            if data:
                seen.extend(data)
            else:
                time.sleep(0.02)

    def person():
        time.sleep(0.3)
        os.write(user_master, b"abc\r")
        until(lambda: b"got abc" in seen, "the echo through the attach")
        os.write(user_master, b"\x1c")  # the detach key

    threads = [
        threading.Thread(target=watch, daemon=True),
        threading.Thread(target=person, daemon=True),
    ]
    for t in threads:
        t.start()
    got = CL.attach(
        sock,
        CL.Hello(mode="rw", name="person"),
        stdin=user_tty,
        stdout=user_tty,
        detach_key="\x1c",
        timeout=5,
    )
    done.set()
    assert got.ok and got.reason == "detached", got
    assert b"got abc" in seen
    until(lambda: not CL.status(sock, 5).status["writer"], "the writer lease to free")
    os.close(user_master)
    os.close(user_tty)


def test_the_supervisor_runs_in_a_systemd_scope_of_its_own_when_systemd_can(
    repo, tmp_path, request
):
    from ddflow.services.ptysup.launch import UNIT

    if not UNIT.systemd_available():
        pytest.skip("no systemd --user here: the fallback is the plain session the other tests use")
    cfg = configured(repo)
    cfg.lanes.job_unit = "required"  # a scope, or a refusal: never an uncontained supervisor
    work = started(repo, cfg, tmp_path, LINES)
    request.node.work_dirs.append(work)
    pid = SP.read_state(work)["supervisor_pid"]
    mine = Path("/proc/self/cgroup").read_text()
    theirs = Path(f"/proc/{pid}/cgroup").read_text()
    assert "ddflow-job-" in theirs and theirs != mine


# -- review findings (RS-pty-supervisor critic round 1) ------------------------------------------


def test_a_malformed_or_wrongly_shaped_hello_is_refused_and_the_lane_goes_on(start):
    work = start(LINES)
    sock = SP.socket_path(work)
    for body in (b"not json", b"[1]", b'"s"', b"{}"):
        raw = PT.connect_unix(sock, 5)
        raw.sendall(W.pack(W.HELLO, body))
        raw.settimeout(5)
        got = b""
        while chunk := raw.recv(4096):
            got += chunk
        assert b"protocol" in got, body  # a REFUSE naming the protocol, then the connection ends
        raw.close()
    for kind in (W.RESIZE, W.SIGNAL):  # wrong-shaped control bodies after a good hello
        link = CL.connect(sock, 5)
        assert CL._hello(link, CL.Hello(mode="rw"), 5).ok
        link.send(W.pack(kind, b"[1]"))
        link.close()
    assert CL.status(sock, 5).status["state"] == "running"


def test_a_refused_adoption_does_not_raise_the_owner_floor(repo, tmp_path, request):
    cfg = configured(repo)
    work = started(repo, cfg, tmp_path, LINES, owner="A", epoch=5)
    request.node.work_dirs.append(work)
    sock = SP.socket_path(work)
    person = CL.connect(sock, 5)
    assert CL._hello(
        person, CL.Hello(mode="rw", name="person"), 5
    ).ok  # epoch 0: a stranger holding the lease
    refused = CL.send(sock, CL.Hello(owner="B", epoch=6, name="adopter"), b"x", 5)
    assert not refused.ok and "writer lease is held by person" in refused.reason
    st = CL.status(sock, 5).status
    assert (st["owner"], st["epoch"]) == (
        "A",
        5,
    )  # nobody was fenced by an adoption that did not happen
    assert CL.tail(sock, CL.Hello(owner="A", epoch=5), 10, 5).ok  # the owner is still welcome
    person.close()


def test_the_calls_do_not_change_the_hello_they_are_given(start):
    work = start(LINES)
    hello = CL.Hello(mode="rw", owner="", epoch=0, name="x", replay=7)
    before = (hello.mode, hello.replay)
    CL.tail(SP.socket_path(work), hello, 100, 5)
    CL.redraw(SP.socket_path(work), hello, 5)
    CL.signal_lane(SP.socket_path(work), hello, "WINCH", 5)
    assert (hello.mode, hello.replay) == before


def test_a_sigterm_that_arrives_mid_run_stops_the_lane_with_an_intact_log(start):
    work = start(LINES)
    st = SP.read_state(work)
    for _ in range(5):  # a burst: the handler only notes it, the loop acts once
        os.kill(st["supervisor_pid"], signal.SIGTERM)
    until(lambda: not alive(st["supervisor_pid"]), "the supervisor to end")
    assert IO.verify(work).ok
    stops = [f for f in frames(work) if f["kind"] == "marker" and "stop requested" in f["data"]]
    assert len(stops) == 1


def test_two_starts_at_once_make_one_supervisor(repo, tmp_path, request):
    import threading

    cfg = configured(repo)
    results = []

    def go():
        results.append(LA.start(repo, cfg, "lane-a", child(tmp_path, LINES)))

    threads = [threading.Thread(target=go) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sum(r.ok for r in results) == 1, [r.reason for r in results]
    assert all("already has a running pty supervisor" in r.reason for r in results if not r.ok), [
        r.reason for r in results
    ]
    request.node.work_dirs.append(next(r.work for r in results if r.ok))


def test_a_state_without_a_start_time_cannot_vouch_for_a_live_pid():
    assert not SP.supervisor_alive({"supervisor_pid": os.getpid()})
    assert SP.supervisor_alive(
        {"supervisor_pid": os.getpid(), "supervisor_start": SP.pid_start(os.getpid())}
    )
    assert not SP.supervisor_alive({"supervisor_pid": os.getpid(), "supervisor_start": "1"})


def test_the_detach_key_must_be_one_control_character():
    from ddflow.config import _KNOB_CHECKS

    check = _KNOB_CHECKS["pty_sup.detach_key"]
    assert not check("\x1c") and not check("\x04")
    for bad in ("a", "ab", "", "é", 5):
        assert check(bad), bad


def test_the_module_entry_refuses_an_unknown_flag_instead_of_running_in_the_foreground(tmp_path):
    from ddflow.services.ptysup.__main__ import main

    assert main([str(tmp_path / "spec.json"), "--daemonise"]) == 2
    assert main([]) == 2


def test_a_connected_socket_blocks_after_the_connect_as_documented(start):
    work = start(LINES)
    sock = PT.connect_unix(SP.socket_path(work), 0.5)
    assert sock.gettimeout() is None  # the timeout was for connecting, not for the whole session
    sock.close()
