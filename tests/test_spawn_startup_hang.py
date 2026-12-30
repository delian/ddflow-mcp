"""fix-B-kilo-run-startup-hang: a spawned lane that hangs at STARTUP is stopped long before the idle
bound, restarted a bounded number of times ONLY while nothing was observed, its evidence kept, and
ended as failed after the last try (operator 2026-12-29).

Seen live: `kilo run` sometimes made no model request and no ddflow hook call until the caller's
timeout killed it. Only the FAKE client runs here, in a private lane home: no real agent, no model,
no network beyond loopback."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _wait import scaled, wait_until
from test_lane_launch_generic import RECORDING, STREAM_RULES
from test_spawn_run import FAKE_AGENT, SECRET, _cfg, _clean_env, lane_holder, proj, run, spawn  # noqa: F401

from ddflow.adapters import proctree as P
from ddflow.config import Config
from ddflow.services.lanes import registry as REG
from ddflow.services.lanes import watchdog as W

# ruff: noqa: F811

TOOL_RULE = """
[[rule]]
emit = "tool"
when = { path = "type", equals = "tool" }
fields = { name = "name" }
"""
#: A client by mode: `hang` says nothing ever; `once` hangs on its first start only; `tool` runs one
#: tool and then says nothing. Each start is counted, and writes its own log in the lane home.
CLIENT = """#!{py}
import json, os, sys, time
if "--version" in sys.argv:
    print("2.1.0"); sys.exit(0)
root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(root, "starts"), "a") as f:
    f.write("x")
n = os.path.getsize(os.path.join(root, "starts"))
log = os.path.join(os.environ["HOME"], ".local", "share", "client", "log")
os.makedirs(log, exist_ok=True)
keys = " ".join(v for v in os.environ.values() if v.startswith("sk-test"))
with open(os.path.join(log, "client.log"), "a") as f:
    f.write("filler\\n" * 300000 + "client start %d: waiting for the config, key " % n + keys + "\\n")
if "{mode}" == "tool":
    sys.stdout.write(json.dumps({{"type": "system", "session_id": "s-1"}}) + "\\n")
    sys.stdout.write(json.dumps({{"type": "tool", "name": "Read"}}) + "\\n")
    sys.stdout.flush()
    time.sleep(600)
if "{mode}" == "hang" or n == 1:
    time.sleep(600)
os.execv({py!r}, [{py!r}, {fake!r}, {recording!r}, "--read-stdin"])
"""


def _client(proj: Path, tmp_path: Path, mode: str) -> None:
    rec = tmp_path / "recording.jsonl"
    rec.write_text(RECORDING)
    p = tmp_path / "bin" / "claude"
    p.write_text(
        CLIENT.format(py=sys.executable, fake=str(FAKE_AGENT), recording=str(rec), mode=mode)
    )
    p.chmod(0o755)
    (proj / Config().lanes.stream_rules_dir / "claude.toml").write_text(STREAM_RULES + TOOL_RULE)


def _starts(tmp_path: Path) -> int:
    p = tmp_path / "starts"
    return p.stat().st_size if p.exists() else 0


def _run_to_end(proj: Path) -> tuple[str, dict, list[dict]]:
    """(lane, its registry entry, its `lane.ended` payloads) once the supervisor finished."""
    code, got, raw = run(proj)
    assert code == 0, raw
    lane = got["lane"]["id"]

    def over() -> bool:
        e = REG.read(proj, lane)
        return e is not None and e.state not in REG.LIVE_STATES

    wait_until(over, scaled(120))
    ends = []
    for f in (proj / ".ddflow" / "events").glob("*.jsonl"):
        for ln in f.read_text().splitlines():
            e = json.loads(ln)
            if e["kind"] == "lane.ended" and e["data"].get("lane") == lane:
                ends.append(e["data"])
    entry = REG.read(proj, lane)
    assert entry is not None
    return lane, entry.to_dict(), ends


def _evidence(proj: Path, lane: str) -> list[Path]:
    return sorted(REG.directory(proj).glob(f"{lane}.hang-*.txt"))


def _bounds(proj: Path, retries: int, start_s: int | None = None, idle_s: int | None = None) -> int:
    start_s = int(scaled(4)) if start_s is None else start_s
    _cfg(
        proj, "lanes", run_start_s=start_s, run_start_retries=retries, stop_grace_s=1,
        run_idle_s=int(scaled(20)) if idle_s is None else idle_s,
    )  # fmt: skip
    return start_s


# --- end to end ------------------------------------------------------------------------------


def test_a_client_that_always_hangs_is_restarted_then_ends_failed_with_evidence(proj, tmp_path):
    _client(proj, tmp_path, "hang")
    _bounds(proj, retries=1)
    lane, entry, ends = _run_to_end(proj)

    assert _starts(tmp_path) == 2  # one restart, then no more: the retry limit
    assert [e["class"] for e in ends] == ["startup_hang"], ends
    why = ends[0]["detail"]
    assert "2 start(s)" in why and "run_start_s" in why
    # the log redacts a path under $HOME and the host name in a lane id: the file is still named
    assert (
        ".ddflow/local/lanes/<lane>.hang-2.txt" in why
        and "REDACTED" not in why.split("evidence:")[1]
    )
    assert entry["state"] == REG.FAILED and "startup" in entry["detail"]
    assert lane_holder(proj, "X-1") != lane  # nothing was done: the item is ready again

    files = _evidence(proj, lane)
    assert len(files) == 2
    for f in files:
        text = f.read_text()
        assert " claude state " in text and "wchan " in text  # the process tree and its wait states
        assert "waiting for the config" in text  # the client's own log ...
        assert SECRET not in text  # ... redacted
        assert f.stat().st_size < 40_000  # ... and bounded (the log is 2 MB)
        assert f.stat().st_mode & 0o077 == 0


def test_a_client_that_hangs_once_then_works_is_restarted_and_goes_on(proj, tmp_path):
    _client(proj, tmp_path, "once")
    _bounds(proj, retries=2)
    lane, entry, ends = _run_to_end(proj)

    assert _starts(tmp_path) == 2
    assert [e["class"] for e in ends] == ["no_result"], ends  # its recording ran to the end
    assert entry["state"] == REG.ENDED
    assert len(_evidence(proj, lane)) == 1


def test_a_client_quiet_after_a_tool_ran_is_never_restarted(proj, tmp_path):
    _client(proj, tmp_path, "tool")
    start_s = _bounds(proj, retries=2)
    _cfg(proj, "lanes", run_idle_s=start_s * 2)
    lane, _entry, ends = _run_to_end(proj)

    assert _starts(tmp_path) == 1  # repeating it could repeat the tool
    assert [e["class"] for e in ends] == ["idle_timeout"], ends
    assert _evidence(proj, lane) == []


def test_with_no_retries_the_first_hang_ends_the_lane(proj, tmp_path):
    _client(proj, tmp_path, "hang")
    _bounds(proj, retries=0)
    _lane, _entry, ends = _run_to_end(proj)
    assert _starts(tmp_path) == 1
    assert [e["class"] for e in ends] == ["startup_hang"], ends


def test_zero_turns_the_startup_limit_off(proj, tmp_path):
    _client(proj, tmp_path, "hang")
    _bounds(proj, retries=2, start_s=0, idle_s=int(scaled(4)))
    lane, _entry, ends = _run_to_end(proj)
    assert _starts(tmp_path) == 1
    assert [e["class"] for e in ends] == ["idle_timeout"], ends
    assert _evidence(proj, lane) == []


# --- what counts as observed ------------------------------------------------------------------


def test_the_startup_verdict_fires_only_while_nothing_was_observed():
    wd = W.Watchdog(idle_s=900, wall_s=0, start=100.0, start_s=120)
    assert wd.verdict(219.0) == "" and wd.verdict(221.0) == "start"
    wd.touch(130.0, "started")
    assert wd.verdict(500.0) == ""  # a stream event: the idle bound alone from here


def _su():
    """Imported late: on code without the limit the end-to-end cases still run, and fail."""
    from ddflow.services.lanes import startup

    return startup


def _probe(tmp_path, **kw):
    log = tmp_path / "agent.jsonl"
    log.write_text("before\n")
    mark = tmp_path / "mark"
    mark.write_text("")
    args = {
        "handle": SimpleNamespace(unread=0), "pid": 4242, "mark": mark,
        "laid": mark.stat().st_mtime_ns, "log": log,
        "connections": lambda _pid: 0,
    }  # fmt: skip
    args.update(kw)
    return _su().Probe.begin(**args), args


def test_nothing_observed_is_a_hang(tmp_path):
    probe, _ = _probe(tmp_path)
    assert probe() == _su().QUIET


def test_a_hook_call_is_observed_by_the_guard_mark(tmp_path):
    probe, args = _probe(tmp_path)
    os.utime(args["mark"], (0, 0))
    assert probe() == _su().SEEN


def test_an_event_in_the_lanes_log_is_observed(tmp_path):
    probe, args = _probe(tmp_path)
    with args["log"].open("a") as f:
        f.write("a hook wrote\n")
    assert probe() == _su().SEEN


def test_a_line_no_stream_rule_reads_is_observed(tmp_path):
    probe, _ = _probe(tmp_path, handle=SimpleNamespace(unread=1))
    assert probe() == _su().SEEN


@pytest.mark.parametrize("open_ones", [1, None])
def test_an_open_or_unreadable_connection_is_not_taken_for_a_hang(tmp_path, open_ones):
    """A client prints nothing while its model request is pending (seen live on kilo 7.8.40)."""
    probe, _ = _probe(tmp_path, connections=lambda _pid: open_ones)
    assert probe() == _su().BUSY


def test_connections_of_a_process_tree_are_those_that_leave_it():
    server = socket.create_server(("127.0.0.1", 0))
    child = subprocess.Popen(
        [
            sys.executable, "-c",
            "import socket,sys;a=socket.create_server(('127.0.0.1',0));"
            "b=socket.create_connection(a.getsockname());c=a.accept();"
            f"d=socket.create_connection(('127.0.0.1',{server.getsockname()[1]}));"
            "print(flush=True);sys.stdin.read()",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )  # fmt: skip
    try:
        assert child.stdout is not None
        child.stdout.readline()
        got = P.tree_connections(child.pid)
        if got is None:
            pytest.skip("no procfs here")
        assert got == [server.getsockname()[1]]  # the pair inside the tree is not one
    finally:
        child.kill()
        child.wait()
        server.close()


@pytest.mark.parametrize(
    ("rules", "hook", "judged"),
    [(True, False, True), (False, True, True), (True, True, True), (False, False, False)],
)
def test_a_client_is_judged_when_its_stream_or_its_hook_can_show_a_tool(rules, hook, judged):
    """With neither, a tool it ran would go unseen and a restart would repeat it."""
    assert _su().can_judge(rules, hook) is judged


def test_evidence_never_overwrites_an_earlier_hang(tmp_path):
    directory = REG.directory(tmp_path)
    directory.mkdir(parents=True)
    earlier = directory / "lane-a.hang-2.txt"
    earlier.write_text("earlier")
    got = _su().keep_evidence(
        tmp_path, "lane-a", pid=0, home=tmp_path / "home", secrets=(), patterns=(), said="hung"
    )
    assert got.name == "lane-a.hang-3.txt" and earlier.read_text() == "earlier"


def _fake_proc(root: Path, namespaces: dict[int, str], rows: dict[str, list[str]]) -> Path:
    """A procfs of a root process (the first pid) and its children, each with one socket whose
    inode is its pid; ``rows`` are the root's tcp tables as (local, remote, inode)."""
    top = next(iter(namespaces))
    for pid, ns in namespaces.items():
        d = root / str(pid)
        (d / "fd").mkdir(parents=True)
        (d / "ns").mkdir()
        (d / "ns" / "net").symlink_to(ns)
        (d / "fd" / "3").symlink_to(f"socket:[{pid}]")
        ppid = 1 if pid == top else top
        (d / "stat").write_text(f"{pid} (c) S {ppid} " + " ".join("0" for _ in range(20)))
    (root / str(top) / "net").mkdir()
    for table, got in rows.items():
        lines = ["header"]
        lines += [f"0: {a} {b} 01 0:0 0:0 0 0 0 {inode} 1" for a, b, inode in got]
        (root / str(top) / "net" / table).write_text("\n".join(lines) + "\n")
    return root


def test_a_process_in_another_network_namespace_makes_the_answer_unknown(tmp_path):
    """Its sockets are in a table that is not read: "none" would restart a lane with a request out."""
    proc = _fake_proc(tmp_path, {10: "net:[1]", 11: "net:[2]"}, {"tcp": []})
    assert P.tree_connections(10, procfs=proc) is None
    assert P.tree_connections(0, procfs=proc) is None


@pytest.mark.parametrize("mapped", ["0000000000000000FFFF0000", "00000000000000000000FFFF"])
def test_the_two_ends_of_a_dual_stack_pair_match_on_either_byte_order(tmp_path, mapped):
    v4 = "0100007F"
    proc = _fake_proc(
        tmp_path,
        {10: "net:[1]", 11: "net:[1]"},
        {"tcp": [(f"{v4}:1000", f"{v4}:2000", "10")],
         "tcp6": [(f"{mapped}{v4}:2000", f"{mapped}{v4}:1000", "11")]},
    )  # fmt: skip
    assert P.tree_connections(10, procfs=proc) == []


def _watch(busy=None, probe=None, ticks=30, start_s=50.0, on=None):
    """Drive ``W.run`` on a fake clock, one tick per 10 s; the stops it made."""
    now, stops = [0.0], []
    wd = W.Watchdog(idle_s=0, wall_s=0, start=0.0, start_s=start_s)

    class Done:
        n = 0

        def wait(self, every_s):
            self.n += 1
            now[0] += every_s
            return self.n > ticks

    W.run(wd, lambda: now[0], stops.append, Done(), every_s=10.0, busy=busy,
          probe=(lambda: probe(wd, now[0])) if probe else None)  # fmt: skip
    return stops


def test_a_run_that_was_in_flight_is_a_sign_of_life_after_it_ends():
    ticks = iter(range(100))
    assert _watch(busy=lambda: next(ticks) < 20, probe=lambda _wd, _t: "quiet") == []


def test_an_event_that_arrives_while_the_probe_runs_is_not_forgotten():
    def probe(wd, now):
        wd.touch(now, "started")
        return "quiet"

    assert _watch(probe=probe) == []


def test_a_stop_asked_while_a_hung_start_is_cleared_away_starts_nothing(monkeypatch):
    from ddflow.api import spawn_supervise as SS

    launches, ended = [], []
    lanes = SimpleNamespace(
        repo=Path("."), e=SimpleNamespace(lane="l", item="X-1"), t=None, asked=[], evidence=[],
        cfg=SimpleNamespace(lanes=SimpleNamespace(run_start_retries=2)),
        log=SimpleNamespace(append=lambda *a: None),
        run=lambda _r: SimpleNamespace(hung=True),
    )  # fmt: skip
    monkeypatch.setattr(SS.LN, "launch", lambda _req: launches.append(1) or object())
    monkeypatch.setattr(SS, "_dispose", lambda *a: lanes.asked.append(1))  # the stop arrives here
    monkeypatch.setattr(SS.REG, "stop_requested", lambda *a: False)
    monkeypatch.setattr(SS.REG, "update", lambda *a, **k: None)
    monkeypatch.setattr(SS, "_fail", lambda *a: ended.append(a[4]) or 1)
    assert SS._start_client(lanes, None) == 1
    assert len(launches) == 1 and ended == ["operator_stopped"]


def test_a_fifo_named_like_a_log_never_blocks_the_evidence(tmp_path):
    """The home is the client's: opening a FIFO would block the watchdog, and nothing would stop."""
    home = tmp_path / "home"
    home.mkdir()
    os.mkfifo(home / "trap.log")
    (home / "real.log").write_text("real line\n")
    said: list[str] = []
    t = threading.Thread(
        target=lambda: said.append(
            _su()
            .keep_evidence(tmp_path, "l", pid=0, home=home, secrets=(), patterns=(), said="hung")
            .read_text()
        ),
        daemon=True,
    )
    t.start()
    t.join(scaled(5))
    assert said and "real line" in said[0]


def test_a_sign_of_life_while_the_stop_is_being_made_withdraws_it():
    now, asked = [0.0], []
    wd = W.Watchdog(idle_s=100, wall_s=0, start=0.0, start_s=50.0)

    class Done:
        def wait(self, every_s):
            now[0] += every_s
            return now[0] > 200

    W.run(wd, lambda: now[0], lambda kind: bool(asked.append(kind)), Done(), every_s=10.0)
    assert asked == ["start", "idle"] and wd.seen  # it answered False: watched on, then silent


@pytest.mark.parametrize("keep_fails", [True, False])
def test_the_hung_lane_is_stopped_even_when_keeping_evidence_fails(keep_fails):
    from ddflow.api import spawn_startup as ST

    stops: list[str] = []
    wd = W.Watchdog(idle_s=0, wall_s=0, start=-100.0, start_s=1.0)
    done = threading.Event()

    def keep(_said):
        if keep_fails:
            raise ValueError("unexpected")

    def stop(why, *_a):
        stops.append(why)

    ST._start_watchdog(wd, stop, done, lambda: False, lambda: "", lambda: "quiet", keep)
    wait_until(lambda: bool(stops), scaled(10))
    done.set()
    assert stops == [ST.HUNG]


def test_pruning_a_lane_removes_its_evidence(tmp_path):
    directory = REG.directory(tmp_path)
    directory.mkdir(parents=True)
    REG.write(REG.Entry(lane="gone", repo=str(tmp_path), state=REG.FAILED, ended_at=1.0))
    (directory / "gone.hang-1.txt").write_text("x")
    assert REG.prune(tmp_path, keep=0, now=10.0) == ["gone"]
    assert not (directory / "gone.hang-1.txt").exists()
