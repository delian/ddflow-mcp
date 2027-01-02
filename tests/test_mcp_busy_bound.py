"""fix-B-lane-mcp-busy-bound: a hot MCP verb answers `busy` instead of outliving its client.

A lane's MCP client gives a call tens of seconds. While another process held the events lock a
heartbeat or a claim waited `[lease].acquire_timeout_s` (30 s) and a gate record
`[lease].record_lock_wait_s` (180 s), so the lane saw -32001 and did not know what happened.
The lock is held here by a REAL other process, and every verb in `BUSY_BOUND` is called for real.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import run_cli
from helpers import rpc_call

from ddflow.api import surf_mcp as SURF
from ddflow.infra.log import (
    AppendLockTimeout,
    EventLog,
    _flock,
    bounded_wait,
    busy_if_stuck,
    busy_meta,
    events_lock,
)
from ddflow.infra.log import _lock as LK
from ddflow.infra.log._busy import current
from ddflow.services import harnessreg as HR
from ddflow.surfaces import mcp_codeskew as CS
from ddflow.surfaces.mcp import OFFLOADED, Server
from ddflow.surfaces.mcp._core import BUSY_BOUND

#: The bound under test, far below the log's own waits (30 s and 180 s). Nothing here judges the
#: wall time of a call: a loaded or slow host stretches it. What is judged is what the call asked
#: the lock for; the time it took is recorded for reference (`_note_time`).
BOUND_S = 0.4


def _note_time(record_property, what: str, seconds: float) -> None:
    record_property(f"time: {what}", f"{seconds * 1000:.1f} ms")


_HOLDER = (
    "import fcntl,sys,time\n"
    "f=open(sys.argv[1],'a')\n"
    "fcntl.flock(f,fcntl.LOCK_EX)\n"
    "print('held',flush=True)\n"
    "time.sleep(float(sys.argv[2]))\n"
)


@contextmanager
def _held(repo: Path, for_s: float = 600) -> Iterator[int]:
    """Another process holds the events lock; yields its pid."""
    lock = repo / ".ddflow" / "events.lock"
    p = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(lock), str(for_s)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert p.stdout is not None and p.stdout.readline().strip() == "held"
        yield p.pid
    finally:
        p.kill()
        p.communicate()


@pytest.fixture
def lock_waits(monkeypatch) -> list[float]:
    """The time each wait for the events lock was GIVEN (not how long a loaded host took to get
    there): a bounded call is proven by the budgets it asked the lock for, which no CPU load
    changes, where a wall-clock ceiling on the whole call fails on a slow start."""
    given: list[float] = []
    real = LK.fair_lock

    def spy(lock, timeout_s, *a, **kw):
        if Path(lock).name == "events.lock":
            given.append(timeout_s)
        return real(lock, timeout_s, *a, **kw)

    monkeypatch.setattr(LK, "fair_lock", spy)
    return given


def _knob(repo: Path, seconds: float) -> None:
    assert run_cli(repo, "config", "--set", "mcp.busy_after_s", str(seconds))[0] == 0


@pytest.fixture
def project(repo: Path) -> Path:
    assert run_cli(repo, "init")[0] == 0
    _knob(repo, BOUND_S)
    log = EventLog(repo, "lane")
    log.append("phase.added", "P", {"title": "a phase"})
    for t in ("T0", "T1"):
        log.append("task.added", t, {"title": f"{t} work", "parent": "P", "globs": [f"{t}.py"]})
    log.append("bug.found", "B1", {"summary": "the parser drops the last row"})
    log.append("bug.found", "B2", {"summary": "colours are wrong in the dark theme"})
    return repo


def _server(repo: Path) -> Server:
    """A connection whose first call is behind it: the session-start preamble is not under test."""
    srv = Server(repo, agent="lane")
    srv._first_call_done = True
    return srv


def _disk(repo: Path) -> dict[str, bytes]:
    """Everything a write could leave behind: the project's files, the log, git's refs and
    worktrees. Machine-local derived state (`.ddflow/local`) is not a record."""
    # Judged by the path INSIDE the project: a temp root that itself sits under `.ddflow/local/`
    # (PYTEST_DEBUG_TEMPROOT, as the lanes and the ci gate set it) must not hide every file.
    rels = {p: p.relative_to(repo) for p in sorted(repo.rglob("*")) if p.is_file()}
    out = {
        str(rel): p.read_bytes()
        for p, rel in rels.items()
        if ".git" not in rel.parts and rel.parts[:2] != (".ddflow", "local")
    }
    for args in (("for-each-ref",), ("worktree", "list")):
        out[" ".join(args)] = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, check=True
        ).stdout
    return out


def test_disk_sees_a_project_whose_temp_root_is_under_ddflow_local(tmp_path: Path):
    """B8619d8f9ac: the lanes and the ci gate put pytest's temp root under `.ddflow/local/`; the
    snapshot judged the whole path, saw no file at all, and "the retry wrote something" failed."""
    repo = tmp_path / ".ddflow" / "local" / "tmp" / "lane" / "proj"
    (repo / ".ddflow" / "local").mkdir(parents=True)
    (repo / ".ddflow" / "events").mkdir()
    (repo / ".ddflow" / "events" / "lane.jsonl").write_text("{}\n")
    (repo / ".ddflow" / "local" / "derived.json").write_text("{}")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    seen = {k for k in _disk(repo) if k.startswith(".ddflow")}
    assert seen == {".ddflow/events/lane.jsonl"}, seen


def _text(result: dict) -> str:
    return "\n".join(c["text"] for c in result["content"])


#: One ordinary call per bounded verb. `test_every_bounded_verb_is_tried` keeps it complete.
CALLS: dict[str, dict[str, object]] = {
    "ddflow_claim": {"id": "T1"},
    "ddflow_heartbeat": {"id": "T0"},
    "ddflow_release": {"id": "T0", "note": "done with it"},
    "ddflow_gate_record": {
        "id": "T0",
        "gate": "research",
        "outcome": "passed",
        "evidence": "read the parser and its tests",
    },
    "ddflow_gate_skip": {"id": "T0", "gate": "research", "reason": "nothing to research"},
    "ddflow_task_add": {"id": "N1", "title": "a brand new idea", "phase": "P"},
    "ddflow_update": {"id": "T1", "title": "retitled"},
    "ddflow_bug_found": {"summary": "saving twice loses the header"},
    "ddflow_bug_invalid": {"id": "B2", "reason": "works as drawn"},
    "ddflow_research_add": {
        "question": "does the cache survive a restart?",
        "verdict": "CONFIRMED",
        "claim": "it does",
        "probe": "restart",
        "probe_output": "kept",
    },
    "ddflow_decision_add": {"title": "use tabs", "decision": "tabs it is"},
    "ddflow_lesson_add": {"title": "read the log first", "rule": "open it before guessing"},
    "ddflow_memory_add": {"text": "the build box has 8 cores"},
    "ddflow_session_start": {},
    "ddflow_session_note": {"text": "half way"},
    "ddflow_session_prompt": {"text": "please fix the parser"},
}


def test_every_bounded_verb_is_tried():
    assert set(CALLS) == set(BUSY_BOUND)


def test_a_bounded_bug_filing_runs_no_command():
    """`bug found` runs a repro command or a test when it is given one, before its append: a busy
    answer would then run it again on every retry. Over MCP it takes neither, so it stays bounded;
    giving it either needs it out of `BUSY_BOUND` first."""
    from ddflow.surfaces.tools import TOOLS

    assert not {"repro_cmd", "test", "repro_capture"} & set(TOOLS["ddflow_bug_found"]["properties"])


def test_a_long_run_is_never_bounded():
    """A finished gate, review or landing must outwait the lock: its outcome is paid for."""
    long = OFFLOADED | {"ddflow_merge", "ddflow_complete", "ddflow_pause", "ddflow_stop"}
    assert not BUSY_BOUND & long


@pytest.mark.parametrize("verb", sorted(CALLS))
def test_a_busy_verb_writes_nothing_and_its_retry_succeeds(project, monkeypatch, lock_waits, verb):
    """The lock is taken AFTER the call's first look at it (that look is off here), so the verb
    runs up to its own append and must have left nothing behind by then."""
    monkeypatch.setattr(SURF, "busy_if_stuck", lambda _path: None)
    srv = _server(project)
    assert not rpc_call(srv, "ddflow_claim", id="T0").get("isError")
    if verb in ("ddflow_session_note", "ddflow_session_prompt"):
        rpc_call(srv, "ddflow_session_start")
    args = CALLS[verb]
    if verb == "ddflow_heartbeat":  # an ordinary renewal just after a claim is not logged
        assert run_cli(project, "config", "--set", "lease.renew_log_min_s", "0")[0] == 0
    before = _disk(project)
    lock_waits.clear()  # the set-up above waited for nothing; only the held call is judged

    with _held(project) as pid:
        busy = rpc_call(srv, verb, **args)

    text = _text(busy)
    assert text.startswith("busy: retry in "), text
    assert f"lock held by pid {pid} (" in text and "nothing was written" in text.lower()
    meta = busy["_meta"]
    assert meta["exit"] == 2 and meta["busy"] is True
    assert meta["retry_in_s"] >= 1 and f"pid {pid}" in meta["holder"]
    assert not busy.get("isError")
    # bounded by what it asked the lock for, not by the wall time a loaded host took to get there
    assert lock_waits and sum(lock_waits) <= BOUND_S + 0.05, lock_waits  # the call's whole budget
    assert _disk(project) == before

    again = rpc_call(srv, verb, **args)  # the very same call, once the lock is free
    assert not again.get("isError"), again
    assert "busy" not in again.get("_meta", {}) and again.get("_meta", {}).get("exit", 0) == 0, (
        again
    )
    assert _disk(project) != before


def test_a_stuck_lock_is_answered_before_the_log_is_read(project, monkeypatch):
    """Folding a large log takes longer than the bound: a lock that stays held is said first."""
    srv = _server(project)
    monkeypatch.setattr(srv, "_invoke", lambda *a: pytest.fail("the verb ran"))
    with _held(project) as pid:
        out = rpc_call(srv, "ddflow_heartbeat", id="T0")
    assert _text(out).startswith("busy: retry in ") and f"pid {pid}" in out["_meta"]["holder"]


def test_a_lock_that_changes_hands_is_not_stuck(project, record_property):
    """Busy writers one after another: the verb takes its turn, it is not refused up front."""
    lock = events_lock(project)
    done = threading.Event()

    def hold_on_and_off() -> None:
        while not done.is_set():
            with _flock(lock, 10):
                time.sleep(0.3)

    writers = [threading.Thread(target=hold_on_and_off) for _ in range(2)]
    for w in writers:
        w.start()
    try:
        time.sleep(0.1)
        with bounded_wait(60):  # a lock wrongly taken for stuck would sit here for the minute
            t0 = time.monotonic()
            busy_if_stuck(lock)  # raises, after the minute, were it taken for stuck
            _note_time(record_property, "first look at a busy lock", time.monotonic() - t0)
    finally:
        done.set()
        for w in writers:
            w.join()


def test_the_first_look_polls_and_does_not_spin(project, monkeypatch):
    real, looks = LK.fsio.file_lock, []

    def counted(path, timeout_s, **kw):
        looks.append(path)
        return real(path, timeout_s, **kw)

    monkeypatch.setattr(LK.fsio, "file_lock", counted)
    # The polling loop on its own clock: on a loaded host one look outlasted the whole 1 s bound,
    # so there was no second look to count (Bf89485b4bc). Sleeping moves the clock; reading it
    # moves it a little, so a loop that never sleeps still ends, after thousands of looks.
    now = [0.0]

    def monotonic() -> float:
        now[0] += 0.0001
        return now[0]

    def sleep(s: float) -> None:
        now[0] += s

    monkeypatch.setattr(LK, "time", SimpleNamespace(monotonic=monotonic, sleep=sleep))
    with _held(project), bounded_wait(1.0), pytest.raises(AppendLockTimeout):
        busy_if_stuck(events_lock(project))
    assert 2 <= len(looks) < 1.0 / LK._STUCK_POLL_S + 60  # the rest: naming the holder rescans


def test_the_first_look_leaves_no_trace(tmp_path):
    """No lock file yet (nothing was ever written): none is made, and there is nothing to wait for."""
    with bounded_wait(1):
        busy_if_stuck(tmp_path / ".ddflow" / "events.lock")
    assert list(tmp_path.iterdir()) == []


def test_a_lock_whose_holder_has_no_name_is_not_called_stuck(project, monkeypatch):
    """Without the holder's note or the kernel's pid, writers one after another look the same:
    nothing proves the lock stuck, so the first look leaves it to the verb's own wait."""
    monkeypatch.setattr(LK, "holder", lambda _path: None)
    monkeypatch.setattr(LK, "_locks_holder", lambda _id: 0)
    with _held(project), bounded_wait(0.5):
        assert busy_if_stuck(events_lock(project)) is None  # no busy raised


def test_a_filing_stores_its_bundle_only_under_the_lock(project, monkeypatch):
    """The repro bundle is content-addressed and shared; a busy filing must store none, so it
    is put in the store only once the events lock is held, never removed after."""
    from ddflow.infra.blobstore import BlobStore

    puts: list[bool] = []
    real = BlobStore.put

    def put(self, ref, raw):
        puts.append(bool(LK._HELD.get(LK._held_key(events_lock(project)))))
        return real(self, ref, raw)

    monkeypatch.setattr(BlobStore, "put", put)
    out = rpc_call(_server(project), "ddflow_bug_found", summary="the export drops the footer")
    assert not out.get("isError") and puts == [True], (out, puts)


def test_a_holder_named_before_and_after_its_note_is_one_holder(project, monkeypatch):
    """The note follows the lock: the kernel's pid alone, then the note, is still one hold."""
    notes = iter([None, None])
    monkeypatch.setattr(LK, "holder", lambda _p: next(notes, {"pid": 7, "at": 1.0}))
    monkeypatch.setattr(LK, "_locks_holder", lambda _id: 7)
    with _held(project), bounded_wait(0.5), pytest.raises(AppendLockTimeout):
        busy_if_stuck(events_lock(project))


def test_a_second_hold_of_the_same_process_is_a_moving_lock(project, monkeypatch):
    notes = iter([{"pid": 7, "at": 1.0}, {"pid": 7, "at": 1.0}])
    monkeypatch.setattr(LK, "holder", lambda _p: next(notes, {"pid": 7, "at": 2.0}))
    with _held(project), bounded_wait(5):
        assert busy_if_stuck(events_lock(project)) is None  # no busy raised


def test_the_line_behind_a_released_lock_is_not_its_holder(tmp_path, monkeypatch):
    monkeypatch.setattr(LK, "queue_length", lambda _p: 2)
    with bounded_wait(5) as bound:
        exc = LK._busy_timeout(tmp_path / "events.lock", bound)
    assert str(exc).startswith("busy: retry in 3 s, the lock was just released. 2 waiting in line.")
    assert exc.holder == "" and busy_meta(str(exc))["holder"] == ""


def test_a_held_lock_nobody_can_name_is_not_called_released(project, monkeypatch):
    """No /proc/locks (not Linux) and no holder note: the reply must not say the lock is free."""
    monkeypatch.setattr(LK, "_holder_note", lambda _p: "")
    monkeypatch.setattr(LK, "holder_text", lambda _p, **_kw: "")
    with _held(project), bounded_wait(5) as bound:
        exc = LK._busy_timeout(events_lock(project), bound)
    assert "cannot name" in str(exc) and "released" not in str(exc), str(exc)
    assert exc.holder == "" and busy_meta(str(exc))["holder"] == ""


def test_a_lock_that_cannot_be_probed_is_not_called_busy(project, monkeypatch):
    """The verb meets the same trouble and names it; `busy, retry` would hide it for ever."""

    probes: list[object] = []

    def broken(*_a, **_kw):
        probes.append(_a)
        raise PermissionError("no")

    with _held(project):  # held, and its holder named: only the probe can say "not stuck"
        monkeypatch.setattr(LK.fsio, "file_lock", broken)
        with bounded_wait(0.5):
            assert busy_if_stuck(events_lock(project)) is None  # no busy raised
        monkeypatch.undo()
    assert probes


def test_a_family_call_is_bounded_as_its_member(project):
    with _held(project):
        out = rpc_call(_server(project), "ddflow_memory", action="add", text="a fact")
    assert _text(out).startswith("busy: ")


def _as_harness(monkeypatch) -> None:
    """The connection is a harness known by its session variable, whatever shell runs the suite:
    only then does a first call have a session to start."""
    known = [var for h in HR.load() if h.env for var in h.env.session_id]
    assert known, "no packaged harness names a session variable: nothing would start a session"
    for var in known:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv(known[0], "busy-bound-probe")  # any one: the registry names them


@pytest.mark.parametrize("verb,args", [("ddflow_show", {"id": "T0"}), ("ddflow_brief", {})])
def test_a_read_does_not_wait_for_the_lock(
    project, monkeypatch, record_property, lock_waits, verb, args
):
    """Also on a connection's FIRST call, which starts a session beside its answer: that write
    asks for the lock with the bound, never with the log's own 30 s."""
    monkeypatch.setenv("DDFLOW_SESSION_FIRST_CALL", "true")
    _as_harness(monkeypatch)
    srv = Server(project, agent="lane")
    lock_waits.clear()
    with _held(project):
        t0 = time.monotonic()
        out = rpc_call(srv, verb, **args)
        _note_time(record_property, f"{verb} beside a held lock", time.monotonic() - t0)
    assert not out.get("isError") and "busy" not in _text(out)[:20]
    assert sum(lock_waits) <= BOUND_S + 0.05, lock_waits
    # `brief` carries the start itself, so it writes nothing; `show` had one start to record
    assert bool(lock_waits) is (verb == "ddflow_show"), lock_waits


def test_the_knob_at_zero_waits_as_before(project):
    assert run_cli(project, "config", "--set", "lease.acquire_timeout_s", "1")[0] == 0
    _knob(project, 0)
    with _held(project):
        out = rpc_call(_server(project), "ddflow_memory_add", text="a fact")
    assert _text(out).startswith("AppendLockTimeout: could not acquire ")
    assert out["_meta"] == {"exit": 2}


def test_an_unbounded_verb_keeps_the_log_own_wait(project):
    """The bound is the named verbs', not everything that arrives over MCP."""
    assert run_cli(project, "config", "--set", "lease.acquire_timeout_s", "1")[0] == 0
    with _held(project):
        out = rpc_call(_server(project), "ddflow_phase_add", id="P9", title="another phase")
    assert "busy: " not in _text(out) and "could not acquire" in _text(out)


# -- the bound itself --------------------------------------------------------------------


def test_the_bound_is_for_the_call_not_for_each_wait(project, monkeypatch):
    log = EventLog(project, "lane")
    real, given = LK.fair_lock, []

    def timed(path, timeout_s, **kw):
        given.append(timeout_s)
        return real(path, timeout_s, **kw)

    with _held(project), bounded_wait(0.6):
        # What each wait is allowed, not the wall time around all eight: on a loaded host the
        # eight refusals took over 3.5 s with a single shared budget (Bf89485b4bc).
        monkeypatch.setattr(LK, "fair_lock", timed)
        for _ in range(8):
            with pytest.raises(AppendLockTimeout) as e:
                log.append("memory.recorded", "M", {"text": "x"}, lock_timeout_s=60)
            assert e.value.busy
    # one shared budget is spent by the first wait; eight fresh ones would each get 0.6 s
    assert given == [0.6] + [0.0] * 7


def test_after_a_write_the_wait_is_the_log_own_and_never_called_busy(project):
    """Half a call is on disk: `busy, nothing was written` would be a lie, and giving up early
    would leave it half done, so the rest of the call waits as long as it always did."""
    log = EventLog(project, "lane", lock_timeout_s=1.5)
    with bounded_wait(0.1):
        log.append("memory.recorded", "M1", {"text": "x"})
        with _held(project):
            t0 = time.monotonic()
            with pytest.raises(AppendLockTimeout) as e:
                log.append("memory.recorded", "M2", {"text": "y"})
            assert time.monotonic() - t0 >= 1.5
    assert not e.value.busy and not str(e.value).startswith("busy")


def test_what_follows_the_answer_does_not_delay_it(
    project, monkeypatch, record_property, lock_waits
):
    """Wave stamping runs after the verb wrote. It is best effort (the next write does it), so it
    must not hold a ready answer back for the log's whole wait."""
    from ddflow.api import waves

    taken: list[list[float]] = []

    def restamp(repo, agent=""):
        with _held(repo):
            asked = len(lock_waits)
            t0 = time.monotonic()
            try:
                EventLog(repo, "lane").append("memory.recorded", "MW", {"text": "stamp"})
            finally:
                taken.append(lock_waits[asked:])
                _note_time(record_property, "the stamp after the answer", time.monotonic() - t0)

    monkeypatch.setenv("DDFLOW_WAVES_AUTO_STAMP", "true")
    monkeypatch.setattr(waves, "restamp", restamp)
    out = rpc_call(_server(project), "ddflow_task_add", id="N2", title="some new work", phase="P")
    assert json.loads(out["content"][0]["text"])["schema"].startswith("task_add@")
    assert taken and taken[0] and sum(taken[0]) <= BOUND_S + 0.05, taken


def test_outside_a_bound_nothing_changes(project):
    with _held(project):
        with pytest.raises(AppendLockTimeout) as e:
            EventLog(project, "lane", lock_timeout_s=0.3).append(
                "memory.recorded", "M", {"text": "x"}
            )
    assert not e.value.busy and str(e.value).startswith("could not acquire ")


def test_a_claim_handed_to_a_fresh_process_is_bounded_too(project, monkeypatch, record_property):
    """A server older than the code on disk runs the claim in a new ddflow process."""
    monkeypatch.setattr(CS, "changed", lambda: ["ddflow/x.py"])
    monkeypatch.setattr(SURF, "busy_if_stuck", lambda _path: None)  # taken after the first look
    given: list[float] = []
    real = CS.fresh_write

    def spy(*a, busy_after_s=0.0, **kw):
        given.append(busy_after_s)
        return real(*a, busy_after_s=busy_after_s, **kw)

    monkeypatch.setattr(CS, "fresh_write", spy)
    srv = _server(project)
    before = _disk(project)
    with _held(project) as pid:
        t0 = time.monotonic()
        out = rpc_call(srv, "ddflow_claim", id="T1")
        _note_time(record_property, "a claim in a fresh process", time.monotonic() - t0)
    # the other process was given what is left of this call's bound, and gave up by it: `busy`
    assert len(given) == 1 and 0 < given[0] <= BOUND_S, given
    meta = out["_meta"]
    assert meta["fresh_process"] and meta["busy"] is True, out
    assert meta["retry_in_s"] >= 1 and meta["holder"].startswith(f"pid {pid} ("), meta
    assert _text(out).startswith("busy: retry in ") and f"pid {pid} (" in _text(out)
    assert _text(out).count("busy: retry in ") == 1, _text(out)  # not twice
    assert _disk(project) == before
    assert rpc_call(srv, "ddflow_claim", id="T1")["_meta"]["exit"] == 0


def test_a_fresh_process_gets_what_is_left_of_the_bound(project, monkeypatch):
    """One holder took most of the bound and let go: the next wait must not start it over."""
    given: list[float] = []

    def spent(_path):
        current().spend(0.3)

    def fresh(*_a, busy_after_s=0.0, **_kw):
        given.append(busy_after_s)
        return {"content": [{"type": "text", "text": "ok"}], "_meta": {"exit": 0}}

    monkeypatch.setattr(SURF, "busy_if_stuck", spent)
    monkeypatch.setattr(CS, "fresh_write", fresh)
    rpc_call(_server(project), "ddflow_claim", id="T1")
    assert given == [pytest.approx(BOUND_S - 0.3)]


def test_the_answer_of_another_process_reads_back_as_the_same_fields(tmp_path):
    """Nobody holds the lock any more when the text is built: the answer says that, names no one."""
    with bounded_wait(5) as bound:
        exc = LK._busy_timeout(tmp_path / "events.lock", bound)
    assert "just released" in str(exc)
    assert busy_meta(f"ddflow: AppendLockTimeout: {exc}\nmore") == {
        "busy": True,
        "retry_in_s": exc.retry_in_s,
        "holder": exc.holder,
        "text": str(exc),
    }
    assert busy_meta("could not acquire the lock") == {}


# -- real contention ---------------------------------------------------------------------

_LANE = """
import json, sys, time
from pathlib import Path
from ddflow.surfaces.mcp import Server
from ddflow.infra.log import _lock as LK
asked, real = [], LK.fair_lock
def spy(lock, timeout_s, *a, **kw):
    asked.append(timeout_s)
    return real(lock, timeout_s, *a, **kw)
LK.fair_lock = spy
repo, name, n = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
srv = Server(repo, agent=name)
srv._first_call_done = True
busy = worst = most = 0
for i in range(n):
    give_up = time.monotonic() + 240  # the lock is held until the last lane has met it
    while True:
        asked.clear()
        t0 = time.monotonic()
        out = srv.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {
            "name": "ddflow_memory_add",
            "arguments": {"id": f"{name}-{i}", "text": f"{name} learned fact {i}", "relation": "new"}}})["result"]
        worst = max(worst, time.monotonic() - t0)
        if not out.get("_meta", {}).get("busy"):
            break
        busy += 1
        most = max(most, sum(asked))  # what a refused call asked the lock for, in all
        if busy == 1:
            print("met the lock", flush=True)
        assert out["_meta"]["retry_in_s"] >= 1 and out["content"][0]["text"].startswith("busy: ")
        if time.monotonic() > give_up:
            sys.exit("starved")
        time.sleep(0.05)
    if out.get("isError") or out.get("_meta", {}).get("exit", 0):
        sys.exit(json.dumps(out))
print(json.dumps({"busy": busy, "worst": worst, "most": most}))
"""


def test_four_lanes_under_a_held_lock_write_each_record_exactly_once(project, record_property):
    """Four lane processes write while a fifth holds the lock for longer than the bound: calls
    are refused as busy, retried, and every record lands once, none twice, none lost."""
    lanes, each = 4, 3
    procs: list[subprocess.Popen] = []
    hung = threading.Timer(240, lambda: [p.kill() for p in procs])  # ends the reads below as well
    hung.start()
    try:
        with _held(project):  # until every lane has met it: a fixed time ended before they started
            for k in range(lanes):
                procs.append(
                    subprocess.Popen(
                        [sys.executable, "-c", _LANE, str(project), f"lane{k}", str(each)],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        cwd=Path(__file__).resolve().parents[1],
                    )
                )
            met = [p.stdout.readline().strip() for p in procs]
        hung.cancel()
        outs = [p.communicate(timeout=240) for p in procs]
    finally:  # a hung lane must not outlive the test and hold the lock for the next one
        hung.cancel()
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.communicate()
    assert met == ["met the lock"] * lanes, outs
    assert all(p.returncode == 0 for p in procs), outs
    stats = [json.loads(out.splitlines()[-1]) for out, _ in outs]
    assert all(s["busy"] for s in stats), stats  # every lane met the held lock
    # a call refused up front asked for nothing; one refused later asked within its bound
    assert all(s["most"] <= BOUND_S + 0.05 for s in stats), stats
    _note_time(record_property, "the slowest of the lanes' calls", max(s["worst"] for s in stats))
    got = [
        e.subject
        for e in EventLog(project, "reader").read_all()
        if e.kind == "memory.recorded" and e.subject.startswith("lane")
    ]
    assert sorted(got) == sorted(f"lane{k}-{i}" for k in range(lanes) for i in range(each))
