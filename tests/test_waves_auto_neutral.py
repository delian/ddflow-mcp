"""Bug B-restamp-non-graph-events: a prompt, a note, a gate record, a triage or an approval
request folded and planned the whole queue again, although none of them can move a wave.

Two halves. The PROOF: folding any declared kind that does not count onto a graph with every
shape a wave depends on leaves the waves and the stamping plan as they were. The BUDGET: counted
in a real `ddflow` process (whole-log reads, folds, restamps), a command that writes only such
events costs what it costs with stamping off, and one that moves the graph restamps once.
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import state

from ddflow.api import waves_auto as WA
from ddflow.config import Config
from ddflow.core.eventkinds import load_dir
from ddflow.core.events import Event
from ddflow.core.model import HANDLERS, fold
from ddflow.infra.log import EventLog
from ddflow.services import waves as W

ROOT = Path(__file__).resolve().parents[1]
DECLARED = {k.name: k for k in load_dir()}
#: Every declared kind a restamp is skipped after, whatever its payload.
NEUTRAL = sorted(k for k in DECLARED if not WA.moves_waves(Event(kind=k, subject="A", data={})))

# -- the proof -----------------------------------------------------------------------------


def _ev(kind: str, subject: str, lamport: int, data: dict | None = None) -> Event:
    """An event as the log holds it. (`helpers.make_event` cannot carry a payload field named
    `kind`, which most of these have.)"""
    ts = f"2026-01-01T00:00:{lamport:02d}Z"
    e = Event(kind=kind, subject=subject, data=data or {}, agent="lane", lamport=lamport, ts=ts)
    return dataclasses.replace(e, id=e.compute_id())


LEASE = _ev(
    "lease.acquired", "B", 20,
    {"kind": "task", "holder": "lane", "at": 1000.0, "ttl_s": 600, "globs": ["b.py"]},
)  # fmt: skip
#: Every shape a wave comes from: a chain, a phase whose needs bind its tasks, an umbrella, a
#: cycle, a documents-only task, and an item in each state (running, blocked, done, abandoned).
GRAPH = [
    _ev("phase.added", "P1", 1, {"title": "P1"}),
    _ev("phase.added", "P2", 2, {"title": "P2", "needs": ["P1"], "needs_apply": "tasks"}),
    _ev("task.added", "A", 3, {"title": "A", "parent": "P1", "globs": ["a.py"]}),
    _ev("task.added", "B", 4, {"title": "B", "needs": ["A"], "globs": ["b.py"]}),
    _ev("task.added", "C", 5, {"title": "C", "parent": "P2", "globs": ["c.py"]}),
    _ev("task.added", "DOC", 6, {"title": "DOC", "parent": "P2", "globs": ["docs/x.md"]}),
    _ev("task.added", "U", 7, {"title": "U", "globs": ["u.py"]}),
    _ev("task.added", "U1", 8, {"title": "U1", "parent": "U", "needs": ["B"]}),
    _ev("task.added", "X", 9, {"title": "X", "needs": ["Y"]}),
    _ev("task.added", "Y", 10, {"title": "Y", "needs": ["X"]}),
    _ev("task.added", "DONE", 11, {"title": "DONE"}),
    _ev("task.added", "GONE", 12, {"title": "GONE"}),
    _ev("task.added", "HELD", 13, {"title": "HELD", "needs": ["DONE"]}),
    _ev("item.completed", "DONE", 14, {"kind": "task"}),
    _ev("item.abandoned", "GONE", 15, {"kind": "task", "reason": "r"}),
    _ev("item.blocked", "HELD", 16, {"kind": "task", "reason": "r"}),
    _ev("bug.found", "BUG", 17, {"summary": "s", "item": "A"}),
    _ev("session.started", "S", 18),
    _ev("ask.requested", "Q", 19, {"id": "Q", "type": "approval", "verb": "v", "digest": "d"}),
    LEASE,
    _ev("item.started", "B", 21, {"kind": "task"}),
]
ITEMS = ["A", "B", "C", "DOC", "U", "U1", "X", "Y", "DONE", "GONE", "HELD", "P1", "P2"]
#: What an item is made of, smuggled into the payload: a handler that copied any of it onto the
#: item would move a wave here.
SMUGGLED = {
    "needs": ["U1"], "parent": "P1", "removed": True, "tags": ["decide"], "globs": ["src/z.py"],
    "state": "done", "status": "done", "kind": "task", "needs_apply": "phase", "inherit": True,
}  # fmt: skip
_VALUE = {
    "str": "A", "int": 1, "float": 1.0, "bool": True, "list": ["A"], "dict": {}, "null": None,
}  # fmt: skip


def _payload(kind: str) -> dict:
    """One value of a declared type for every field the kind declares."""
    data = {f: _VALUE[types[0]] for f, types in DECLARED[kind].fields.items()}
    if kind.startswith("lease."):  # one the standing lease answers to, so the handler acts
        data |= {"holder": "lane", "event": LEASE.id, "at": 1100.0}
    return data


def _plan(events: list[Event]) -> W.Plan:
    return W.plan(fold(events), Config())


def test_the_fixture_graph_has_the_shapes_it_claims():
    waves = _plan(GRAPH).waves
    assert {i: waves[i] for i in ("A", "B", "C", "DOC", "U1", "U", "X", "HELD")} == {
        "A": 0, "B": 1, "C": 1, "DOC": 0, "U1": 2, "U": 3, "X": None, "HELD": 0,
    }  # fmt: skip


def _names_an_item(kind: str) -> bool:
    """Its handler creates the item it names when the log has none (`handlers._common._item`)."""
    return "new" in fold([_ev(kind, "new", 1, _payload(kind))]).items


@pytest.mark.parametrize("kind", NEUTRAL)
def test_a_neutral_kind_leaves_every_wave_where_it_was(kind):
    before = _plan(GRAPH)
    exact = _payload(kind)
    payloads = [exact]
    if not kind.endswith(".updated"):  # a record edit refuses a field its kind has not got
        payloads += [{**SMUGGLED, **exact}, {**exact, **SMUGGLED}]
    for subject in ITEMS if _names_an_item(kind) else [*ITEMS, "BUG", "S", "Q"]:
        for data in payloads:
            after = _plan([*GRAPH, _ev(kind, subject, 50, data)])
            assert after == before, (subject, data)


def test_a_gate_is_never_recorded_for_an_item_the_log_has_not_got(repo):
    """Folding one would CREATE an open item, and with it a wave: the writer refuses it."""
    assert run_cli(repo, "init")[0] == 0
    before = len(EventLog(repo, "probe").read_all())
    words = ("gate", "record", "NONE", "research", "--outcome", "unavailable", "--reason", "x")
    assert run_cli(repo, *words)[0] != 0
    assert len(EventLog(repo, "probe").read_all()) == before


@pytest.mark.parametrize(
    "kind",
    [
        "session.prompt", "session.note", "session.started", "session.ended", "gate.started",
        "gate.passed", "gate.failed", "gate.partial", "gate.unavailable", "gate.skipped",
        "review.triaged", "ask.requested", "ask.answered", "ask.consumed", "approval.granted",
        "approval.used", "lease.acquired", "lease.renewed", "controller.heartbeat",
    ],
)  # fmt: skip
def test_the_frequent_kinds_that_move_nothing_do_not_count(kind):
    assert kind in NEUTRAL


def test_the_list_names_only_declared_kinds():
    """A misspelt name would skip nothing, silently."""
    assert sorted(WA.WAVE_NEUTRAL_KINDS - set(DECLARED)) == []


@pytest.mark.parametrize(
    "kind",
    [
        "task.added", "phase.added", "task.removed", "phase.removed", "item.completed",
        "phase.completed", "item.abandoned", "item.reopened", "item.started", "item.blocked",
        "item.unblocked", "item.resolved", "item.reworked", "phase.need_lifted",
        "record.corrected", "record.extended", "pr.opened", "pr.merged", "pr.closed",
    ],
)  # fmt: skip
def test_a_kind_that_can_move_a_wave_counts(kind):
    assert kind in HANDLERS
    assert WA.moves_waves(_ev(kind, "A", 50))


@pytest.mark.parametrize(
    "kind", ["zeta.happened", "gate.novel", "session.novel", "lease.novel", "ask.novel", ""]
)
def test_an_unregistered_kind_counts_even_in_a_neutral_family(kind):
    assert kind not in HANDLERS
    assert WA.moves_waves(Event(kind=kind, subject="A", data={}))


@pytest.mark.parametrize(
    ("kind", "data", "moves"),
    [
        ("task.updated", {"title": "t", "body": "b"}, False),
        ("phase.updated", {"priority": 1}, False),
        ("task.updated", {"needs": ["A"]}, True),
        ("task.updated", {"globs": ["src/z.py"]}, True),  # nobody compared it with the old globs
        ("task.updated", {"parent": "P1", "title": "t"}, True),
        ("task.updated", {"kind": "doc"}, True),
        ("task.updated", {"tags": ["wave:9"]}, True),
        ("task.updated", {}, True),
        ("zeta.updated", {"title": "t"}, True),
    ],
)
def test_an_item_edit_counts_by_its_fields(kind, data, moves):
    assert WA.moves_waves(_ev(kind, "A", 50, data)) is moves


# -- the budget ----------------------------------------------------------------------------

#: Counts the whole-log reads, the folds and the restamps of one CLI run, and prints them as the
#: last line of stderr.
COUNTER = """
import sys
from ddflow.core import model
from ddflow.infra.log import EventLog
from ddflow.surfaces import cli
from ddflow.api import waves
n = {"reads": 0, "folds": 0, "restamps": 0}
def counted(name, real):
    def call(*a, **k):
        n[name] += 1
        return real(*a, **k)
    return call
real_fold = model.fold
fold = counted("folds", real_fold)
for m in list(sys.modules.values()):
    if getattr(m, "__name__", "").startswith("ddflow") and getattr(m, "fold", None) is real_fold:
        m.fold = fold
EventLog.read_all = counted("reads", EventLog.read_all)
waves.restamp = counted("restamps", waves.restamp)
try:
    code = cli.main(sys.argv[1:])
except SystemExit as e:
    code = e.code
sys.stdout.flush()
print("\\nCOUNTS", n["reads"], n["folds"], n["restamps"], file=sys.stderr)
sys.exit(code)
"""


def _counts(repo: Path, *argv: str, stamping: bool = True) -> tuple[int, int, int]:
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "DDFLOW_AGENT": "me",
        "DDFLOW_WAVES_AUTO_STAMP": "true" if stamping else "false",
    }
    p = subprocess.run(
        [sys.executable, "-c", COUNTER, "--repo", str(repo), *argv],
        capture_output=True, text=True, cwd=repo, env=env, timeout=300,
    )  # fmt: skip
    assert p.returncode == 0, p.stdout + p.stderr
    line = next(ln for ln in reversed(p.stderr.splitlines()) if ln.startswith("COUNTS "))
    reads, folds, restamps = map(int, line.split()[1:])
    return reads, folds, restamps


@pytest.fixture
def queue(repo, monkeypatch):
    """A <- B, stamped; a failed review with a finding to triage; a session that is open."""
    monkeypatch.setenv("DDFLOW_WAVES_AUTO_STAMP", "true")
    monkeypatch.setenv("DDFLOW_AGENT", "me")
    for words in (
        ("init",),
        ("task", "add", "A", "--title", "A", "--globs", "a.py"),
        ("task", "add", "B", "--title", "B", "--globs", "b.py", "--needs", "A"),
        ("session", "start"),
    ):
        code, out, err = run_cli(repo, *words)
        assert code == 0, out + err
    findings = [
        {"severity": "LOW", "location": f"a.py:{n}", "digest": f"d{n}", "detail": f"finding {n}"}
        for n in range(1, 5)
    ]
    EventLog(repo, "me").append(
        "gate.failed",
        "A",
        {
            "gate": "critic",
            "evidence": {"review_kind": "full", "status": "FINDINGS", "chunk_findings": findings},
        },
    )
    return repo


def _wave_of(repo: Path) -> dict[str, list[str]]:
    return {i: W.stamped(it.tags) for i, it in W.open_items(state(repo)).items()}


@pytest.mark.parametrize(
    "words",
    [
        ("session", "prompt", "--text", "do it"),
        ("session", "note", "--text", "do it"),
        ("gate", "record", "A", "research", "--outcome", "unavailable", "--reason", "no tool"),
        ("review", "triage", "A", "--gate", "critic", "--finding", "1", "--refuted",
         "--probe", "`pytest -k one`: no such bug"),
        ("approvals", "question", "which one?"),
    ],
    ids=["prompt", "note", "gate-record", "triage", "ask"],
)  # fmt: skip
def test_a_command_that_moves_no_wave_costs_what_it_costs_without_stamping(queue, words):
    before = len(EventLog(queue, "probe").read_all())
    off = _counts(queue, *words, stamping=False)
    assert len(EventLog(queue, "probe").read_all()) > before, "the command wrote nothing"
    again = [w.replace("do it", "do it now").replace("which one", "which other") for w in words]
    again = ["2" if w == "1" else w for w in again]
    on = _counts(queue, *again)
    assert on == off and on[2] == 0, {"stamping on": on, "stamping off": off}
    assert _wave_of(queue) == {"A": ["wave:0"], "B": ["wave:1"]}


def test_commands_that_move_the_graph_restamp_once_and_land_the_same_waves(queue):
    def run(*words: str) -> dict[str, list[str]]:
        assert _counts(queue, *words)[2] == 1, words
        return _wave_of(queue)

    a, b, c = ["wave:0"], ["wave:1"], ["wave:2"]
    added = run("task", "add", "C", "--title", "C", "--globs", "c.py", "--needs", "B")
    assert added == {"A": a, "B": b, "C": c}
    assert run("update", "C", "--needs", "A") == {"A": a, "B": b, "C": b}
    done = run("abandon", "A", "--reason", "x", "--drop-edges")
    assert done == {"B": a, "C": a}
    assert run("remove", "B", "--reason", "x") == {"C": a}


@pytest.mark.parametrize("auto", [True, False])
def test_a_completion_and_a_reopen_move_the_waves_behind_them(queue, auto):
    """Written raw, so nothing but the guard around the command can be what restamps."""
    cfg = Config.load(queue)
    cfg.waves.auto_stamp = auto
    log = EventLog(queue, "me")
    with WA.keep_stamped(queue, cfg, log, "me"):
        log.append("item.completed", "A", {"kind": "task"})
    assert _wave_of(queue) == {"B": ["wave:0"] if auto else ["wave:1"]}
    with WA.keep_stamped(queue, cfg, log, "me"):
        log.append("item.reopened", "A", {"kind": "task", "reason": "again"})
    assert _wave_of(queue) == {"A": ["wave:0"], "B": ["wave:1"]}


# -- a globs edit (B-globs-edit-skips-restamp) ----------------------------------------------


@pytest.fixture
def phased(queue):
    """DOC, a documents-only task under P2, whose needs (P1, with open work A1) bind its tasks:
    such a task ignores them, so its globs decide its wave ([schedule].docs_ignore_phase_needs)."""
    for words in (
        ("phase", "add", "P1", "--title", "P1"),
        ("phase", "add", "P2", "--title", "P2", "--needs", "P1", "--needs-apply", "tasks"),
        ("task", "add", "A1", "--phase", "P1", "--title", "A1", "--globs", "a1.py"),
        ("task", "add", "DOC", "--phase", "P2", "--title", "DOC", "--globs", "docs/x.md"),
    ):
        code, out, err = run_cli(queue, *words)
        assert code == 0, out + err
    assert _wave_of(queue)["DOC"] == ["wave:0"]
    return queue


def test_a_globs_edit_that_moves_the_wave_restamps_both_ways(phased):
    assert _counts(phased, "update", "DOC", "--globs", "src/z.py")[2] == 1
    assert _wave_of(phased)["DOC"] == ["wave:1"]
    assert _counts(phased, "update", "DOC", "--globs", "docs/y.md")[2] == 1
    assert _wave_of(phased)["DOC"] == ["wave:0"]
    # widened, and with a field that moves nothing beside it
    assert _counts(phased, "update", "DOC", "--add-globs", "src/z.py", "--title", "Doc")[2] == 1
    assert _wave_of(phased)["DOC"] == ["wave:1"]


@pytest.mark.parametrize(
    ("item", "globs"), [("A1", "more.py"), ("DOC", "docs/more.md"), ("A", "docs/more.md")]
)
def test_a_globs_edit_that_moves_no_wave_costs_what_it_costs_without_stamping(phased, item, globs):
    """Code to code, documents to documents, and any edit of a task under no phase."""
    off = _counts(phased, "update", item, "--add-globs", globs, stamping=False)
    on = _counts(
        phased, "update", item, "--add-globs", f"x-{globs}" if item != "DOC" else "docs/z.md"
    )
    assert on == off and on[2] == 0, {"stamping on": on, "stamping off": off}
    assert W.plan(state(phased), Config.load(phased)).edits == []
