"""A write command loads the log once (PP-write-carry-state): after its own append it goes on
with the state it has plus exactly the events written since, its own and other lanes'.

Counted, never timed: whole-log reads that visit the shards and folds of the whole log. The
second half is what the count must not cost: the state carried on equals a fresh fold for every
kind of event, another writer's event is seen by the next step, anything but a plain append is
read again whole, and nothing is read or folded whole while the append lock is held.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import pickle
import sys
import threading
from pathlib import Path

import pytest
from _cli_helpers import run_setup
from conftest import run_cli

from ddflow.api import approvals_harness as AH
from ddflow.api import approvals_question as AQ
from ddflow.api import waves
from ddflow.api.knowledge import sessions as KS
from ddflow.config import Config
from ddflow.core import model
from ddflow.core.eventkinds import load_dir
from ddflow.core.events import Event
from ddflow.core.handlers.asks import asks_of
from ddflow.infra.log import EventLog, _read
from ddflow.infra.log._lock import _HELD, _held_key
from ddflow.services import ticks
from ddflow.services.approvals import harness as H
from ddflow.services.logview import log_view, view_events, view_state

ME = "me"


@pytest.fixture
def proj(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_AGENT", ME)
    monkeypatch.setattr(H, "KILO_DB", repo / "no-kilo.db")  # never the machine's own store
    run_setup(
        repo,
        ["init"],
        ["phase", "add", "P1", "--title", "one"],
        ["task", "add", "T1", "--phase", "P1", "--title", "T1", "--globs", "a.py"],
        ["session", "start", "--model", "claude-opus"],
    )
    return repo


class Cost:
    """Whole-log reads and folds of this process, those under the append lock, and a writer
    from another lane that appends right after this command's first append."""

    def __init__(self, repo: Path, monkeypatch, *, other: bool = False) -> None:
        self.reads = self.folds = self.locked = 0
        self.wrote = False
        key = _held_key(EventLog(repo, "probe").lock_path)

        def counted(name, real):
            def call(*a, **k):
                setattr(self, name, getattr(self, name) + 1)
                self.locked += bool(_HELD.get(key, 0))
                return real(*a, **k)

            return call

        real_fold = model.fold
        fold = counted("folds", real_fold)
        for name, mod in list(sys.modules.items()):
            if name.split(".")[0] == "ddflow" and getattr(mod, "fold", None) is real_fold:
                monkeypatch.setattr(mod, "fold", fold)
        cls = _read._ReadMixin
        monkeypatch.setattr(cls, "_read_all_uncached", counted("reads", cls._read_all_uncached))
        real_append, real_transaction = EventLog.append, EventLog.transaction
        self.due = False

        def they_write() -> None:
            if self.due and not _HELD.get(key, 0):  # the lock is free: another lane gets it
                self.due = False
                data = {"title": "theirs", "parent": "P1"}
                real_append(EventLog(repo, "lane-b"), "task.added", "THEIRS", data)

        def append(log, *a, **k):
            ev = real_append(log, *a, **k)
            if other and not self.wrote:
                self.due = self.wrote = True
            they_write()
            return ev

        @contextlib.contextmanager
        def transaction(log):
            with real_transaction(log) as held:
                yield held
            they_write()

        if other:
            monkeypatch.setattr(EventLog, "append", append)
            monkeypatch.setattr(EventLog, "transaction", transaction)


def _same(a, b) -> bool:
    """Two States say the same: every field, compared by value."""
    return {k: v for k, v in vars(a).items() if not k.startswith("_")} == {
        k: v for k, v in vars(b).items() if not k.startswith("_")
    }


def _answer_in_chat(repo: Path, tmp_path: Path, ask_id: str) -> None:
    """The person's answer to ``ask_id``, in the transcript the harness writes."""
    row = asks_of(model.fold(EventLog(repo).read_all(), strict=False))[ask_id]
    question = H.payload(row, Config.load(repo))["questions"][0]["question"]
    home = tmp_path / "projects" / "slug"
    home.mkdir(parents=True, exist_ok=True)
    asked = {
        "type": "assistant", "uuid": "A1",
        "message": {"content": [{"type": "tool_use", "id": "U1", "name": H.TOOL,
                                 "input": {"questions": [{"question": question}]}}]},
    }  # fmt: skip
    answered = {
        "type": "user", "uuid": "R1", "sourceToolAssistantUUID": "A1",
        "timestamp": "2999-01-01T00:00:00Z",
        "toolUseResult": {"answers": {question: "red"}},
        "message": {"content": [{"type": "tool_result", "tool_use_id": "U1", "content": "x"}]},
        "permissionDecision": {"decision": "accept", "source": "user_temporary"},
    }  # fmt: skip
    (home / "s.jsonl").write_text(json.dumps(asked) + "\n" + json.dumps(answered) + "\n")
    cfg = repo / ".ddflow" / "config.toml"
    text = cfg.read_text() + f'\n[approvals]\ntranscript_dirs = ["{tmp_path / "projects"}"]\n'
    cfg.write_text(text)


def _prompt(repo, _tmp):
    return lambda: KS.session_prompt(repo, "", "do it", agent=ME)


def _implicit_prompt(repo, _tmp):
    """No session is open: the command opens one, then records the prompt under it."""
    assert KS.session_end(repo, "", agent=ME).ok
    return lambda: KS.session_prompt(repo, "", "do it", agent=ME)


def _note(repo, _tmp):
    return lambda: KS.session_note(repo, "", "seen", agent=ME)


def _question(repo, _tmp):
    return lambda: AQ.approvals_question(repo, "which one?", agent=ME)


def _attest(repo, tmp):
    ask = AQ.approvals_question(repo, "which one?", options=["red", "blue"], agent=ME).data["id"]
    _answer_in_chat(repo, tmp, ask)
    return lambda: AH.approvals_attest(repo, ask, agent=ME)


def _attest_all(repo, tmp):
    ask = AQ.approvals_question(repo, "which one?", options=["red", "blue"], agent=ME).data["id"]
    _answer_in_chat(repo, tmp, ask)
    return lambda: AH.approvals_attest_all(repo, agent=ME)


COMMANDS = [_prompt, _implicit_prompt, _note, _question, _attest, _attest_all]
each_command = pytest.mark.parametrize(
    "command", COMMANDS, ids=[c.__name__.strip("_") for c in COMMANDS]
)


@each_command
def test_a_write_reads_and_folds_the_log_once(proj, tmp_path, monkeypatch, command):
    run = command(proj, tmp_path)
    before = len(EventLog(proj).read_all())
    cost = Cost(proj, monkeypatch)
    out = run()
    assert out.exit == 0, out.reason
    assert (cost.reads, cost.folds) == (1, 1)
    assert cost.locked == 0, "the log was read or folded whole under the append lock"
    assert len(EventLog(proj).read_all()) > before


@each_command
@pytest.mark.parametrize("other", [False, True], ids=["alone", "another-lane-writes"])
def test_what_the_command_carried_on_is_a_fresh_fold(proj, tmp_path, monkeypatch, command, other):
    """Also with an event of another lane right after the command's first append: it is in the
    state the command goes on with, at no further whole read."""
    run = command(proj, tmp_path)
    cost = Cost(proj, monkeypatch, other=other)
    with log_view():
        out = run()
        assert out.exit == 0, out.reason
        held, events = view_state(EventLog(proj, ME)), view_events(EventLog(proj, ME))
        assert (cost.reads, cost.folds, cost.locked) == (1, 1, 0)
        assert ("THEIRS" in held.items) is other
        fresh = EventLog(proj, "reader").read_all()
        assert [e.id for e in events] == [e.id for e in fresh]
        assert _same(held, model.fold(fresh, strict=False))


VALUE = {"str": "T1", "int": 1, "float": 1.0, "bool": True, "list": ["T1"], "dict": {}}


@pytest.mark.parametrize("kind", sorted(k.name for k in load_dir()))
def test_every_kind_of_event_is_carried_on_as_a_fresh_fold_has_it(proj, kind):
    """Whatever a command appends after its load, not only what today's commands write."""
    schema = next(k for k in load_dir() if k.name == kind).fields
    data = {f: VALUE[next(t for t in types if t != "null")] for f, types in schema.items()}
    data = {"fields": {}} if kind.endswith(".updated") and "fields" in data else data
    log = EventLog(proj, ME)
    with log_view():
        view_state(log)
        for subject in ("T1", "NEW"):
            log.append(kind, subject, data)
            held = pickle.loads(pickle.dumps(view_state(log)))
            assert _same(held, model.fold(EventLog(proj, "r").read_all(), strict=False)), subject


def _rewritten(repo: Path, _orphan: Event) -> None:
    """The last line of a shard is gone."""
    shard = EventLog(repo, "lane-b").shard
    shard.write_bytes(b"".join(shard.read_bytes().splitlines(keepends=True)[:-1]))


def _merged_in(repo: Path, _orphan: Event) -> None:
    """A merge brought another clone's shard, whose event is older than the newest held."""
    ev = Event("task.added", "OLD", {"title": "old", "parent": "P1"}, "clone-c", 1, "2020-01-01")
    line = json.dumps({**dataclasses.asdict(ev), "id": ev.compute_id()})
    (EventLog(repo).dir / "clone-c.jsonl").write_text(line + "\n")


def _adopted(repo: Path, orphan: Event) -> None:
    """A copy adopts an orphan prompt: the fold then leaves the original out, wherever it is."""
    EventLog(repo, "lane-b").append(
        "session.note", "s", {"text": orphan.data["text"], "adopted_from": orphan.id}
    )


@pytest.mark.parametrize("how", [_rewritten, _merged_in, _adopted], ids=lambda f: f.__name__)
def test_any_change_but_a_plain_append_is_read_again_whole(proj, monkeypatch, how):
    log = EventLog(proj, ME)
    orphan = EventLog(proj, "lane-b").append("session.note", "", {"text": "orphan"})
    EventLog(proj, "lane-b").append("task.added", "SHORT", {"title": "t", "parent": "P1"})
    cost = Cost(proj, monkeypatch)
    with log_view():
        view_state(log)
        how(proj, orphan)
        held = view_state(log)
        assert (cost.reads, cost.folds) == (2, 2)
        assert _same(held, model.fold(EventLog(proj, "r").read_all(), strict=False))


def test_an_unnamed_caller_loads_the_log_once_too(proj, monkeypatch):
    """ddflow works out who calls from a load; the command goes on with that same load."""
    from ddflow.surfaces import cli

    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    monkeypatch.chdir(proj)
    cost = Cost(proj, monkeypatch)
    assert cli.main(["--repo", str(proj), "session", "prompt", "--text", "do it"]) == 0
    assert (cost.reads, cost.folds) == (1, 1)


def test_the_same_words_again_are_still_not_recorded_twice(proj):
    """The hook took the prompt; the agent's own record of it a moment later is the copy."""
    log = EventLog(proj, ME)
    sid = json.loads(run_cli(proj, "--json", "session", "start")[1])["session"]
    log.append("session.prompt", sid, {"text": "do it", "auto": True})
    before = len(log.read_all())
    assert KS.session_prompt(proj, sid, "do it", agent=ME).ok
    assert len(log.read_all()) == before


def test_a_tick_in_its_own_thread_gets_the_loaded_events(proj, monkeypatch):
    """The periodic work of a load runs in a thread, which has no view of its own: asking for
    the events there read the whole log again."""
    got = []

    def due(ctx):
        t = threading.Thread(target=lambda: got.append(len(ctx.log_events())))
        t.start()
        t.join()

    monkeypatch.setattr(ticks, "run_due", due)
    cost = Cost(proj, monkeypatch)
    assert KS.session_prompt(proj, "", "do it", agent=ME).ok
    assert got and got[0] > 0
    assert (cost.reads, cost.folds) == (1, 1)


@pytest.mark.parametrize("stamp", ["restamp", "report"])
@pytest.mark.parametrize("other", [False, True], ids=["alone", "another-lane-writes"])
def test_stamping_the_waves_reads_and_folds_the_log_once(proj, monkeypatch, stamp, other):
    """The check for stale tags, the plan and its repetition under the lock are of one load,
    and a task another lane files after the check is in the plan that is written."""
    monkeypatch.setenv("DDFLOW_WAVES_AUTO_STAMP", "false")
    EventLog(proj, ME).append("task.added", "T2", {"title": "T2", "parent": "P1", "needs": ["T1"]})
    cost = Cost(proj, monkeypatch)
    if other:
        real = waves.batch.apply

        def apply(*a, **k):
            EventLog(proj, "lane-b").append("task.added", "T3", {"title": "T3", "needs": ["T2"]})
            return real(*a, **k)

        monkeypatch.setattr(waves.batch, "apply", apply)
    if stamp == "restamp":
        assert waves.restamp(proj, ME) == 2 + other
    else:
        assert waves.report(proj, {"stamp": True}, ME).data["stamped"] == 2 + other
    assert (cost.reads, cost.folds, cost.locked) == (1, 1, 0)
    items = model.fold(EventLog(proj, "r").read_all(), strict=False).items
    want = {"T1": ["wave:0"], "T2": ["wave:1"]} | ({"T3": ["wave:2"]} if other else {})
    assert {i: items[i].tags for i in want} == want
