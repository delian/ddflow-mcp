"""`brief` and `status` on a big log: the work they do is counted, never timed.

Counted per command on a synthetic fixture log (a real project's is 216k events in ~2000
shards): events parsed from the shard bytes, folds of the log into a State, git subprocesses.
A count does not move with host load, and every one of these was once a multiple of what a
single pass needs (B-perf-brief-status-warm).
"""

from __future__ import annotations

import contextlib
import io
import subprocess
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.infra.log import _parse as P
from ddflow.infra.log import _read as R
from ddflow.services import logfixture
from ddflow.surfaces.cli import main


@pytest.fixture
def project(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    logfixture.generate(tmp_path / ".ddflow" / "events", 1500, seed=5)
    return tmp_path


@pytest.fixture(autouse=True)
def _cold_caches():
    P.clear_parse_cache()
    yield
    P.clear_parse_cache()


def _count_parses(monkeypatch) -> dict[str, int]:
    """Events parsed from shard bytes: every line handed to `_parse_event`."""
    n = {"parsed": 0}
    real = P._parse_event

    def counting(line):
        n["parsed"] += 1
        return real(line)

    monkeypatch.setattr(P, "_parse_event", counting)
    return n


def _run(repo: Path, *argv: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
        main(["--repo", str(repo), "--agent", "tester", *argv])
    return out.getvalue()


def test_a_reread_after_an_append_parses_only_the_append(project, monkeypatch):
    """The parse cache is capped (`max_cached_events`) for a long-lived server; one command's
    scope already holds the whole log in its memo, so inside it the cap must not make the
    second read after an append parse every shard again."""
    cfg = Config.load(project)
    cfg.log.max_cached_events = 10  # far below the log: the old code kept nothing
    log = EventLog(project, "tester", log_cfg=cfg.log)
    other = EventLog(project, "someone-else", log_cfg=cfg.log)
    parsed = _count_parses(monkeypatch)
    with R.read_memo():
        first = len(log.read_all())
        cold = parsed["parsed"]
        assert cold >= first
        other.append("task.added", "TNEW", {"title": "t"})
        grown = len(log.read_all()) - first  # the append, and what the log adds beside it
        assert grown >= 1
        assert parsed["parsed"] - cold <= grown + 2  # the appended lines alone, not the log


def test_what_a_scope_kept_past_the_ceiling_is_gone_when_it_ends(project):
    """A long-lived server must still end every call at its memory ceiling."""
    cfg = Config.load(project)
    cfg.log.max_cached_events = 10
    log = EventLog(project, "tester", log_cfg=cfg.log)
    with R.read_memo():
        log.read_all()
        assert P._cached_events() > 10  # held for the scope
    assert P._cached_events() <= 10
    assert log.dir not in P._MERGED


def _count_folds(monkeypatch) -> dict[str, int]:
    """Folds of the log into a State, wherever a module imported `fold` by name."""
    import sys

    from ddflow.core import model

    n = {"folds": 0}
    real = model.fold

    def counting(*a, **k):
        n["folds"] += 1
        return real(*a, **k)

    for mod in list(sys.modules.values()):
        if mod is not None and getattr(mod, "fold", None) is real:
            monkeypatch.setattr(mod, "fold", counting)
    return n


@pytest.mark.parametrize("cmd", [("brief",), ("status",), ("status", "--full")])
def test_a_read_command_folds_the_log_once(project, monkeypatch, cmd):
    _run(project, *cmd)  # the cold run builds the index (and a first brief plans an upgrade)
    folds = _count_folds(monkeypatch)
    _run(project, *cmd)
    assert folds["folds"] <= 1  # was 2 for brief: `load` folded, then the store folded again


def test_an_append_during_status_does_not_fold_the_log_again(project, monkeypatch):
    """Another agent appends while the command runs (a live project always has one): `status`
    must answer from the events it folded, not read the log again and fold that."""
    from ddflow.api import _base

    _run(project, "status")
    folds = _count_folds(monkeypatch)
    other = EventLog(project, "someone-else")
    real = _base.localize
    hit = {"n": 0}

    def appending(st, log, now):
        if not hit["n"]:
            hit["n"] += 1
            other.append("task.added", "TNEW", {"title": "t"})
        return real(st, log, now)

    monkeypatch.setattr(_base, "localize", appending)
    _run(project, "status")
    assert hit["n"] == 1
    assert folds["folds"] <= 1


def test_the_log_signals_parse_each_gate_timestamp_once(monkeypatch):
    """Four log-derived signals once walked the whole log each and parsed every gate
    outcome's timestamp for each: counted in timestamp parses, never in seconds."""
    from datetime import UTC, datetime

    from ddflow.core import progress as PR
    from ddflow.core.events import Event
    from ddflow.services import flowstate

    now = 1_800_000_000.0
    ts = datetime.fromtimestamp(now - 60, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    events = [
        Event(
            kind="gate.failed" if i % 3 == 0 else "gate.passed",
            subject=f"T{i}",
            data={"gate": "ci"},
            lamport=i + 1,
            ts=ts,
        )
        for i in range(300)
    ]
    seen = {"n": 0}
    real = PR.epoch

    def counting(value):
        seen["n"] += 1
        return real(value)

    monkeypatch.setattr(PR, "epoch", counting)
    signals = flowstate._log_signals(events, now)
    assert signals["gate_failure_rate"] == pytest.approx(1 / 3)
    assert seen["n"] <= len(events)  # was three times that


def test_the_work_of_every_item_is_aggregated_once_per_state(project, monkeypatch):
    """`status` asked for it three times (its tally, the loop detector, the health pass's
    loop detector); each walked the whole log."""
    from ddflow.core import progress as PR
    from ddflow.core.model import fold
    from ddflow.core.progress import tracking

    cfg = Config.load(project)
    events = EventLog(project, "tester", log_cfg=cfg.log).read_all()
    st = fold(events, strict=False)
    calls = {"n": 0}
    real = tracking._absorb

    def counting(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(tracking, "_absorb", counting)
    first = PR.work(events, st)
    PR.work(list(events), st)  # a copy of the same events, as `read_all` hands out
    PR.detect(list(events), st, cfg)
    assert calls["n"] == len(events)
    assert PR.work(events, st).keys() == first.keys()
    st2 = fold(events[:-1], strict=False)  # another State is never answered from the memo
    assert PR.work(events[:-1], st2) is not first
    assert calls["n"] == len(events) + len(events) - 1


def _seed_lapsed_branches(repo: Path, n: int) -> None:
    """``n`` started items whose lease lapsed and whose branch exists, level with main: the
    health pass asks git whether each branch is ahead of the base."""
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from conftest import run_cli

    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    for i in range(n):
        t = f"T{i}"
        subprocess.run(["git", "-C", str(repo), "branch", f"ddflow/{t}"], check=True)
        log.append("task.added", t, {"parent": "P1", "title": t, "globs": [f"src/{t}.py"]})
        log.append("item.started", t, {})
        log.append(
            "lease.acquired",
            t,
            {
                "holder": f"agent{i}",
                "at": 1000.0,
                "ttl_s": 60,
                "worktree": "",
                "branch": f"ddflow/{t}",
                "globs": [f"src/{t}.py"],
            },
        )


def _readies_spawns(repo: Path, monkeypatch) -> int:
    """Git processes the health pass's ready-to-land probe starts for this project."""
    import time

    from ddflow.core.model import fold
    from ddflow.services import healthwatch

    cfg = Config.load(repo)
    st = fold(EventLog(repo, "reader", log_cfg=cfg.log).read_all(), strict=False)
    argv: list = []
    popen = subprocess.Popen

    class CountingPopen(popen):
        def __init__(self, *a, **k):
            argv.append(a[0] if a else k.get("args"))
            super().__init__(*a, **k)

    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", CountingPopen)
        healthwatch._readies(repo, st, cfg, time.time(), alive=lambda who: (False, []))
    return len(argv)


def test_the_ready_probe_git_processes_do_not_grow_with_the_lapsed_branches(tmp_path, monkeypatch):
    """`status`'s health pass asked git for the base branch and for each branch's lead per
    item: two or three processes per lapsed lease. Counted in processes, for 8 and 32 items."""
    counts = {}
    for name, n in (("few", 8), ("many", 32)):
        repo = tmp_path / name
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "base",
            ],
            check=True,
        )
        _seed_lapsed_branches(repo, n)
        counts[name] = _readies_spawns(repo, monkeypatch)
    assert counts["many"] - counts["few"] <= 2, counts


def test_projecting_the_items_does_not_deep_copy_every_gate_record(project, monkeypatch):
    """Rows of the index are built from every item's gate records; `dataclasses.asdict` deep
    copied each one's evidence first (26k calls, two thirds of the projection on a real log)."""
    import dataclasses
    import json

    from ddflow.core.model import fold
    from ddflow.infra.store import _tables

    cfg = Config.load(project)
    st = fold(EventLog(project, "tester", log_cfg=cfg.log).read_all(), strict=False)
    with_gates = [it for it in st.items.values() if it.gates and not it.removed]
    assert with_gates, "the fixture log records gates"
    calls = {"n": 0}
    real = _tables.asdict

    def counting(obj):
        calls["n"] += 1
        return real(obj)

    monkeypatch.setattr(_tables, "asdict", counting)
    rows = _tables._project(st)["items"]
    assert calls["n"] == 0
    by_id = {r.key[0]: r for r in rows}
    for it in with_gates:
        want = json.dumps({g: dataclasses.asdict(r) for g, r in it.gates.items()})
        assert by_id[it.id].values[16] == want


def test_merging_addressed_events_sorts_without_a_python_key_call(monkeypatch):
    """The merge of a whole log sorted 216k events through `Event.sort_key`, a Python call
    each; events that carry their address are keyed by three attribute reads in C."""
    from ddflow.core.events import Event

    events = [
        Event(kind="note", subject="S", data={}, agent=f"a{i % 3}", lamport=(i * 7) % 11, ts="t")
        for i in range(60)
    ]
    events = [Event(**{**e.__dict__, "id": e.compute_id()}) for e in events]
    events += [events[0], events[5]]  # a duplicate shard copy: de-duplicated by address
    want = sorted({e.id: e for e in events}.values(), key=lambda e: (e.lamport, e.agent, e.id))
    calls = {"n": 0}
    real = Event.sort_key

    def counting(self):
        calls["n"] += 1
        return real(self)

    monkeypatch.setattr(Event, "sort_key", counting)
    assert P._sorted_unique(events) == want
    assert calls["n"] == 0
    # one event with no address yet falls back to its hash, as before
    bare = Event(kind="note", subject="S", data={}, agent="z", lamport=0, ts="t")
    out = P._sorted_unique([*events, bare])
    assert bare in out and calls["n"] > 0


def test_the_loss_check_does_not_read_a_shard_nobody_touched(project, monkeypatch):
    """`brief` re-counted every event line of every shard (234 MB on a real log) to find the
    few shards that lost events; a shard of the marked size ending in the marked event is not
    one, and is not read."""
    from ddflow.services import shardmarks as SM

    _run(project, "status")  # `_load` takes the marks
    log = EventLog(project, "tester")
    assert SM.lost(project, log) == []
    reads = {"n": 0}
    for name in ("_scan", "_scan_read"):
        real = getattr(SM, name, None)
        if real is None:
            continue

        def counting(*a, _real=real, **k):
            reads["n"] += 1
            return _real(*a, **k)

        monkeypatch.setattr(SM, name, counting)
    assert SM.lost(project, log) == []
    assert reads["n"] == 0
    # and a shard that did lose its tail is still found
    shard = sorted((project / ".ddflow" / "events").glob("*.jsonl"))[0]
    lines = shard.read_bytes().splitlines(keepends=True)
    shard.write_bytes(b"".join(lines[:-2]))
    assert [g.shard for g in SM.lost(project, log)] == [shard.name]


def test_the_collector_is_paused_while_the_log_is_parsed_and_folded(project, monkeypatch):
    """Parsing and folding build millions of long-lived objects and drop none; the cyclic
    collector re-examining them was a fifth of the time. It is off inside, on again after."""
    import gc

    from ddflow.core.model import fold

    states: dict[str, list[bool]] = {"parse": [], "fold": []}
    real = P._parse_event

    def watching(line):
        states["parse"].append(gc.isenabled())
        return real(line)

    monkeypatch.setattr(P, "_parse_event", watching)
    assert gc.isenabled()
    events = EventLog(project, "tester").read_all()
    assert states["parse"] and not any(states["parse"])
    assert gc.isenabled()
    fold(events, strict=False, observe=lambda st, ev: states["fold"].append(gc.isenabled()))
    assert states["fold"] and not any(states["fold"])
    assert gc.isenabled()

    def boom(st, ev):
        raise RuntimeError("an observer that fails")

    with pytest.raises(RuntimeError):
        fold(events, strict=False, observe=boom)
    assert gc.isenabled()  # never left off


def test_a_collector_someone_else_turned_off_stays_off():
    import gc

    from ddflow.core import gcpause

    gc.disable()
    try:
        with gcpause.paused():
            assert not gc.isenabled()
        assert not gc.isenabled()
    finally:
        gc.enable()


def test_a_context_copied_out_of_a_scope_cannot_keep_a_shard_past_its_end(project):
    """A task started inside a read scope that outlives it still holds the scope's context:
    it must not add to a scope that has already evicted what it kept."""
    import contextvars

    cfg = Config.load(project)
    cfg.log.max_cached_events = 10
    log = EventLog(project, "tester", log_cfg=cfg.log)
    with R.read_memo():
        inner = contextvars.copy_context()
    P.clear_parse_cache()
    inner.run(log.read_all)  # the scope is over: no shard is kept past the ceiling
    assert P._cached_events() <= 10


def test_the_store_folds_again_unless_the_events_are_the_ones_folded(project):
    """The event count alone does not name content: a State folded from other events of the
    same length must not be written to the index as the log's."""
    from ddflow.core.model import fold
    from ddflow.infra.store import Store

    cfg = Config.load(project)
    log = EventLog(project, "tester", log_cfg=cfg.log)
    events = log.read_all()
    same = fold(events, strict=False)
    other = fold(events, strict=False)
    other.items.clear()  # a State that is NOT the log's, with the log's event count
    store = Store(project, cfg)
    assert store._state_of(log, same, list(events)) is same
    assert store._state_of(log, other, [*events[1:], events[0]]) is not other  # other objects order
    assert store._state_of(log, other, None) is not other
    # one event replaced between the two ends: a sample of positions would not see it
    swapped = list(events)
    swapped[len(swapped) // 2 + 1] = events[len(swapped) // 2 + 2]
    assert len(events) > 4
    assert store._state_of(log, other, swapped) is not other


def test_events_of_never_answers_for_another_state_that_reuses_an_id():
    import gc

    from ddflow.api import _base
    from ddflow.core.model import State

    first = State()
    _base.remember_events(first, ["the events of the first"])
    assert _base.events_of(first) == ["the events of the first"]
    stale_id = id(first)
    del first
    gc.collect()
    assert stale_id not in _base._FOLDED_FROM  # dropped with its State
    assert _base.events_of(State()) is None
