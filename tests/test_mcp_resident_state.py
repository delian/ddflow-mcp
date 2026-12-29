"""The MCP server keeps the folded State between read calls (B-perf-mcp-start, D-perf-index 4).

Only tools that read use it. What it answers is always what a fresh read of the log would: an
append of any process is taken in, anything else means the log is read whole again.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest
from _templates import installed_project

from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import logview
from ddflow.surfaces.mcp import Server


@pytest.fixture
def project(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_AGENT", "w1")
    installed_project(repo)
    log = EventLog(repo, "w1")
    log.append("phase.added", "P1", {"title": "One"})
    for i in (1, 2, 3):
        log.append("task.added", f"T{i}", {"title": f"task {i}", "parent": "P1"})
    return repo


def _call(server, name, **args):
    reply = server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    )  # fmt: skip
    return reply["result"]["content"][0]["text"]


def _title(server, item="T1"):
    return json.loads(_call(server, "ddflow_show", id=item))["title"]


@pytest.fixture
def server(project):
    found = Server(project)
    _title(found)  # the first call carries the session's preamble, which reads on its own
    _title(found)
    return found


@pytest.fixture
def cost(monkeypatch):
    """Whole reads and whole folds from here on."""
    counts = {"reads": 0, "folds": 0}
    read, whole = EventLog.read_all, logview.fold

    def read_all(self, *a, **k):
        counts["reads"] += 1
        return read(self, *a, **k)

    def folded(*a, **k):
        counts["folds"] += 1
        return whole(*a, **k)

    monkeypatch.setattr(EventLog, "read_all", read_all)
    monkeypatch.setattr(logview, "fold", folded)
    from ddflow.api import _base

    monkeypatch.setattr(_base, "fold", folded)
    return counts


def test_another_show_on_an_unchanged_log_reads_and_folds_nothing(server, cost):
    assert _title(server) == "task 1" and _title(server, "T2") == "task 2"
    assert cost == {"reads": 0, "folds": 0}


def test_neither_does_one_of_a_caller_ddflow_must_name_itself(project, monkeypatch, cost):
    monkeypatch.delenv("DDFLOW_AGENT")
    server = Server(project)
    _title(server)
    _title(server)
    cost.update(reads=0, folds=0)
    assert _title(server, "T2") == "task 2"
    assert cost == {"reads": 0, "folds": 0}


def test_what_another_process_appends_is_in_the_next_answer(server, project, cost):
    EventLog(project, "someone-else").append("task.updated", "T1", {"title": "renamed"})
    assert _title(server) == "renamed"
    assert cost == {"reads": 0, "folds": 0}, "only what was appended was read"


def test_an_earlier_line_that_changed_before_the_file_grew_is_seen(server, project):
    """The catch-up looks at the last bytes it took, which such an edit leaves alone."""
    log = EventLog(project, "w1")
    log.append("task.added", "T9", {"title": "filler " * 60})
    assert _title(server, "T9")
    raw = log.shard.read_bytes()
    with log.shard.open("r+b") as f:  # in place, as an editor or the redaction does
        f.write(raw.replace(b'"task 1"', b'"TASK 1"'))
    log.append("task.added", "T10", {"title": "after"})
    assert _title(server) == "TASK 1"


def test_an_edit_of_a_last_line_that_had_no_newline_yet_is_seen(server, project):
    """Such a line is shown, but lies past what is hashed: it is not taken as read."""
    log = EventLog(project, "w1")
    log.append("task.added", "T9", {"title": "secret"})
    with log.shard.open("r+b") as f:
        f.truncate(log.shard.stat().st_size - 1)
    assert _title(server, "T9") == "secret"
    raw = log.shard.read_bytes()
    with log.shard.open("r+b") as f:  # same length and id, then the line is ended
        f.write(raw.replace(b'"secret"', b'"hidden"') + b"\n")
    assert _title(server, "T9") == "hidden"


def test_an_edit_of_a_line_that_came_while_the_log_was_first_read_is_seen(project, monkeypatch):
    """It is in the State, but came after the ends of the shards were noted. A call that looks
    once does not take it in a second time, which would put it under the hash."""
    log, real, resident = EventLog(project, "w1"), logview.capture, logview.Resident()
    late: list[int] = []

    def title():
        with resident.scope():
            return logview.view_state(log).items["T9"].title

    def then_appended(directory):
        cursor = real(directory)
        if not late:
            log.append("task.added", "T9", {"title": "secret"})
        late.append(1)
        return cursor

    monkeypatch.setattr(logview, "capture", then_appended)
    assert title() == "secret"
    assert resident._views, "it was read once more, and is kept"
    raw = log.shard.read_bytes()
    with log.shard.open("r+b") as f:
        f.write(raw.replace(b'"secret"', b'"hidden"'))
    log.append("task.added", "T10", {"title": "after"})
    assert title() == "hidden"


def test_a_file_rewritten_between_two_looks_at_it_is_not_taken_for_what_was_read(
    project, monkeypatch
):
    """An append was read; before its hash was taken the file was rewritten, and then it grew."""
    log = EventLog(project, "w1")
    log.append("task.added", "T8", {"title": "filler " * 60})
    resident = logview.Resident()
    with resident.scope():
        assert logview.view_state(log).items["T1"].title == "task 1"
    view = resident._views[log.root]
    log.append("task.added", "T9", {"title": "filler " * 60})
    real, asked = logview.prefix_digests, []

    def rewritten(directory, cursor):
        asked.append(cursor)
        if len(asked) == 2:  # the old beginning was compared; now the new one is hashed
            raw = log.shard.read_bytes()
            with log.shard.open("r+b") as f:
                f.write(raw.replace(b'"task 1"', b'"TASK 1"'))
        return real(directory, cursor)

    monkeypatch.setattr(logview, "prefix_digests", rewritten)
    assert not view.catch_up(log) and len(asked) == 2
    monkeypatch.setattr(logview, "prefix_digests", real)
    log.append("task.added", "T10", {"title": "after"})
    with resident.scope():  # so the log is read whole, and is right again
        items = logview.view_state(log).items
        assert (items["T1"].title, items["T10"].title) == ("TASK 1", "after")


def test_a_call_leaves_nothing_behind_for_the_next_one(server, project):
    """Every read tool that uses the held State, twice: the State is still what a fold gives."""
    from ddflow.surfaces.mcp import _resident

    EventLog(project, "w1").append(
        "lease.acquired", "T1", {"holder": "w1", "ttl_s": 3600, "at": 1.0, "globs": ["a.py"]}
    )
    args = {
        "ddflow_show": {"id": "T1"},
        "ddflow_list": {"kind": "task"},
        "ddflow_recall": {"query": "task"},
        "ddflow_gate_status": {"id": "T1"},
        "ddflow_bug_search": {"text": "task"},
    }
    assert set(args) <= _resident.READS
    for name in sorted(_resident.READS):
        for _ in range(2):
            _call(server, name, **args.get(name, {}))
    log = EventLog(project, "w1")
    with server.resident.scope():
        held = logview.view_state(log)
        assert held == fold(log.read_all(), strict=False)


def test_two_calls_at_once_each_get_a_whole_answer(server, project, monkeypatch):
    """The second does not wait for the first, nor share its State while it is being used."""
    inside, go = threading.Event(), threading.Event()
    real, got = logview.view_state, []

    def slow(log):
        if threading.current_thread().name == "slow":
            inside.set()
            assert go.wait(20)
        return real(log)

    from ddflow.api import _base

    monkeypatch.setattr(_base, "view_state", slow)
    t = threading.Thread(target=lambda: got.append(_title(server)), name="slow")
    t.start()
    assert inside.wait(20)
    EventLog(project, "x").append("task.updated", "T2", {"title": "meanwhile"})
    assert _title(server, "T2") == "meanwhile"
    go.set()
    t.join(20)
    assert got == ["task 1"]


def test_a_write_does_not_use_the_held_state_and_is_seen_after_it(server):
    assert "task 1" in _title(server)
    _call(server, "ddflow_task", action="add", id="T4", title="new one", phase="P1")
    assert _title(server, "T4") == "new one"


def test_it_can_be_switched_off(project, cost):
    (project / ".ddflow" / "local").mkdir(exist_ok=True)
    (project / ".ddflow" / "local" / "config.toml").write_text('[mcp]\nstate_cache = "off"\n')
    server = Server(project)
    assert server.resident is None
    _title(server)
    before = dict(cost)
    _title(server)
    assert cost["reads"] > before["reads"]


def test_the_hash_of_a_shard_is_taken_in_blocks(tmp_path, monkeypatch):
    """A long log is not held a second time, whole, to compare its beginning."""
    from ddflow.core.digest import hasher
    from ddflow.infra.log import _catchup

    text = b"0123456789" * 10
    (tmp_path / "a.jsonl").write_bytes(text)
    monkeypatch.setattr(_catchup, "_READ_CHUNK", 7)
    asked, real = [], hasher()

    class Spy:
        def update(self, block):
            asked.append(len(block))
            real.update(block)

        def hexdigest(self):
            return real.hexdigest()

    monkeypatch.setattr(_catchup, "hasher", Spy)
    assert _catchup._prefix(tmp_path / "a.jsonl", 95) == hasher(text[:95]).hexdigest()
    assert max(asked) == 7 and sum(asked) == 95


def test_a_log_that_is_written_to_at_every_read_is_not_kept(project, monkeypatch):
    log, real, resident = EventLog(project, "w1"), logview.capture, logview.Resident()

    def then_appended(directory):
        cursor = real(directory)
        log.append("task.updated", "T1", {"title": "secret"})
        return cursor

    monkeypatch.setattr(logview, "capture", then_appended)
    with resident.scope():
        assert logview.view_state(log).items["T1"].title == "secret"
    assert not resident._views


@pytest.mark.parametrize("step", ["prefix_digests", "capture", "read_all"])
def test_a_shard_that_vanishes_while_the_log_is_first_read_is_left_out(project, monkeypatch, step):
    """At every step of that read, as in a read that keeps nothing."""
    log, resident = EventLog(project, "w1"), logview.Resident()
    gone = EventLog(project, "w2")
    gone.append("task.added", "T9", {"title": "of a shard that goes"})
    where, name = (EventLog, "read_all") if step == "read_all" else (logview, step)
    real = getattr(where, name)

    def vanished(*args):
        gone.shard.unlink(missing_ok=True)
        return real(*args)

    monkeypatch.setattr(where, name, vanished)
    with resident.scope():
        items = logview.view_state(log).items
        assert "T1" in items and "T9" not in items
    with resident.scope():
        assert "T9" not in logview.view_state(log).items


def test_a_shard_that_came_and_went_while_the_log_was_read_leaves_nothing(project, monkeypatch):
    """Neither look at the shards, before the read and after it, saw the one it read."""
    log, passing = EventLog(project, "w1"), EventLog(project, "w2")
    resident, real, reads = logview.Resident(), EventLog.read_all, []

    def meanwhile(self):
        reads.append(1)
        if len(reads) > 1:
            return real(self)
        passing.append("task.added", "T9", {"title": "of a shard that goes"})
        reads[:] = [1]  # that append may have read the log for itself
        try:
            return real(self)
        finally:
            passing.shard.unlink()

    # a file system that counts whole seconds, or two: no time tells of it
    stat = Path.stat
    monkeypatch.setattr(
        Path,
        "stat",
        lambda p, **kw: (
            os.stat_result((*stat(p, **kw)[:7], 0, 0, 0)) if p == log.dir else stat(p, **kw)
        ),
    )
    monkeypatch.setattr(EventLog, "read_all", meanwhile)
    with resident.scope():
        logview.view_state(log)
    with resident.scope():
        assert "T9" not in logview.view_state(log).items
