"""The change feed's push, which every prompt and tool hook asks, is paid by what was appended and
not by the log (B-perf-hook-fast-path): the log is read whole only when a new line can concern
the reader. Counted, not timed."""

from __future__ import annotations

import os
import random
import time

import pytest

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import hookdoors as HD
from ddflow.services import lane_directive as LD
from ddflow.services import seen as SN

GOVERNS = ("ddflow/services/hookdoors.py",)


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".ddflow").mkdir()
    return tmp_path


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        t = 1_000_000.0

        def wall(self):
            self.t += 1000  # past the throttle at every look
            return self.t

    c = Clock()
    monkeypatch.setattr(HD, "CLOCK", c)
    monkeypatch.setattr(SN, "CLOCK", c)
    return c


@pytest.fixture
def cost(monkeypatch):
    """Whole reads and folds so far."""
    spent = {"reads": 0, "folds": 0}
    read, fold = EventLog.read_all, HD.fold

    def counted_read(self, *a, **kw):
        spent["reads"] += 1
        return read(self, *a, **kw)

    def counted_fold(*a, **kw):
        spent["folds"] += 1
        return fold(*a, **kw)

    monkeypatch.setattr(EventLog, "read_all", counted_read)
    monkeypatch.setattr(HD, "fold", counted_fold)
    return spent


NOTHING = {"reads": 0, "folds": 0}


def _push(repo, reader="lead"):
    cfg = Config.load(repo)
    return HD.push(repo, EventLog(repo, reader, log_cfg=cfg.log), cfg, reader)


def _started(repo, cost):
    """A log with one other writer, and a reader who has looked; counted from here."""
    other = EventLog(repo, "other")
    other.append("task.added", "T1", {"title": "one"})
    _push(repo)
    cost.update(NOTHING)
    return other


def _rule(log, rid, **more):
    fields = {"title": f"rule {rid}", "enforcement": "block", **more}
    log.append("def.recorded", f"rule:{rid}", {"kind": "rule", "id": rid, "fields": fields})


def test_nothing_from_before_the_first_look_is_said(repo, clock):
    """Also of a shard a union merge left out of order: its last line is not its latest."""
    other = EventLog(repo, "other")
    other.append("task.added", "T1", {"title": "one"})
    _rule(other, "r-old")
    lines = other.shard.read_bytes().splitlines(keepends=True)
    other.shard.write_bytes(b"".join([*lines[:-2], lines[-1], lines[-2]]))
    assert _push(repo) == ""
    _rule(other, "r-new")
    text = _push(repo)
    assert "r-new" in text and "r-old" not in text


def test_a_line_that_a_merge_put_before_the_last_one_is_said(repo, clock, cost):
    """The old end is a line's end again, for the new line is as long as the last one."""
    other = _started(repo, cost)
    _rule(other, "r-aa")
    assert "r-aa" in _push(repo)
    _rule(other, "r-bb")
    lines = other.shard.read_bytes().splitlines(keepends=True)
    assert len(lines[-1]) == len(lines[-2])
    other.shard.write_bytes(b"".join([*lines[:-2], lines[-1], lines[-2]]))
    spent = cost["reads"]
    assert "r-bb" in _push(repo) and cost["reads"] == spent + 1


def test_a_line_that_a_merge_put_near_the_beginning_is_said(repo, clock, cost):
    """Far before the bytes that are compared: they are the ones at the old end's place, and every
    byte after the new line moved."""
    other = _started(repo, cost)
    for n in range(40):
        other.append("task.updated", "T1", {"title": f"t{n % 10}"})
    _push(repo)
    _rule(other, "r-early")
    lines = other.shard.read_bytes().splitlines(keepends=True)
    other.shard.write_bytes(b"".join([lines[0], lines[-1], *lines[1:-1]]))
    assert cost == NOTHING
    assert "r-early" in _push(repo)


def test_a_shard_rewritten_at_its_own_length_is_read_when_another_grows(repo, clock, cost):
    other, third = _started(repo, cost), EventLog(repo, "third")
    third.append("task.added", "T2", {"title": "two"})
    _rule(other, "r-aa")
    assert "r-aa" in _push(repo)
    _rule(other, "r-bb")
    *lines, last = other.shard.read_bytes().splitlines(keepends=True)
    other.shard.write_bytes(b"".join([*lines[:-1], last]))  # in the place of r-aa
    third.append("task.updated", "T2", {"title": "renamed"})
    assert "r-bb" in _push(repo)


@pytest.mark.parametrize("grows", ["the same shard", "another one"])
@pytest.mark.parametrize("ticks", [True, False], ids=["the clock moves", "a coarse clock"])
def test_a_line_replaced_far_before_the_end_is_said(repo, clock, cost, monkeypatch, grows, ticks):
    """As long as the one it replaces. A file system may count whole seconds: the times then say
    nothing about a file that was written to just now."""
    other, third = _started(repo, cost), EventLog(repo, "third")
    for n in range(10):  # so that the clocks of all rules have two digits
        third.append("task.added", f"X{n}", {"title": "two"})
    _rule(other, "r-aa")
    for n in range(20):
        other.append("task.updated", "T1", {"title": f"t{n % 10}"})
    assert "r-aa" in _push(repo)
    if not ticks:
        monkeypatch.setattr(HD, "_written_at", lambda *_: [HD.CLOCK.wall()] * 2)
        third.append("task.updated", "X1", {"title": "a look with that clock"})
        _push(repo)
    _rule(other, "r-bb")
    *lines, last = other.shard.read_bytes().splitlines(keepends=True)
    at = next(i for i, line in enumerate(lines) if b"r-aa" in line)
    assert len(last) == len(lines[at])
    lines[at] = last
    other.shard.write_bytes(b"".join(lines))
    (other if grows == "the same shard" else third).append("task.updated", "T1", {"title": "x"})
    assert "r-bb" in _push(repo)


def test_a_step_of_a_lane_nobody_here_launched_reads_no_shard_from_its_start(
    repo, clock, cost, monkeypatch
):
    _started(repo, cost)
    lead, worker = EventLog(repo, "lead"), EventLog(repo, "worker")
    lead.append("session.started", "s1", {"tool": "x"})
    worker.append("task.updated", "T1", {"title": "x"})
    _push(repo)
    asked, real = [], HD.since
    monkeypatch.setattr(HD, "since", lambda d, marks: asked.append(marks) or real(d, marks))
    worker.append("item.completed", "T1", {})
    cost.update(NOTHING)  # that append may read the log for itself
    assert _push(repo) == "" and cost == NOTHING
    assert asked and all(all(marks.values()) for marks in asked)


def test_steps_of_strangers_go_on_costing_nothing(repo, clock, cost):
    """What the cursor knows of the reader's lanes outlives a look that finds nothing."""
    _started(repo, cost)
    worker = EventLog(repo, "worker")
    worker.append("task.updated", "T1", {"title": "x"})
    _push(repo)
    for n in range(5):
        worker.append(("item.started", "item.completed")[n % 2], "T1", {})
        cost.update(NOTHING)
        assert _push(repo) == "" and cost == NOTHING, n


def test_a_time_that_is_trusted_moves_with_any_later_write(repo, monkeypatch):
    """On a file system of whole seconds, and with the old mtime put back."""
    real, wall = HD._written_at, HD.CLOCK.wall()
    monkeypatch.setattr(HD, "_written_at", lambda p: [float(int(t)) for t in real(p)])
    log, lead = EventLog(repo, "other"), EventLog(repo, "lead")
    log.append("task.added", "T1", {"title": "one"})
    sizes = HD._sizes(lead)
    assert HD._shards_now(lead, sizes, SN.Seen())["other.jsonl"][1] == [], "just written"

    class Later:
        @staticmethod
        def wall():
            return wall + 60

    monkeypatch.setattr(HD, "CLOCK", Later)
    kept = HD._shards_now(lead, sizes, SN.Seen())
    was = kept["other.jsonl"][1]
    assert was, "old enough to be trusted"
    cur = SN.Seen(mark=1, sizes=sizes, extra={"shards": kept})
    assert HD._appended(lead, cur, sizes) == []
    time.sleep(1.1)  # the next second of that file system
    log.shard.write_bytes(log.shard.read_bytes().replace(b'"one"', b'"two"'))
    os.utime(log.shard, (was[0], was[0]))
    assert HD._appended(lead, cur, sizes) is None


@pytest.mark.parametrize("ends", [None, "x", {"other.jsonl": "x"}, {"other.jsonl": [1, [], "y"]}])
def test_a_cursor_without_usable_ends_means_the_whole_read(repo, clock, cost, ends):
    """Moved by a door that keeps none, of an earlier version, or damaged."""
    other = _started(repo, cost)
    SN.set_extra(repo, "lead", "shards", ends)
    other.append("task.updated", "T1", {"title": "renamed"})
    assert _push(repo) == "" and cost["reads"] == 1
    other.append("task.updated", "T1", {"title": "again"})
    assert _push(repo) == "" and cost["reads"] == 1  # it has them now


def test_a_log_opened_under_another_name_does_not_tell_who_launched_whom(repo, clock):
    """The launch note stands in the reader's shard, which is then not the log's own."""
    lead, worker, cfg = EventLog(repo, "lead"), EventLog(repo, "worker"), Config.load(repo)
    worker.append("task.added", "T1", {"title": "one"})
    LD.record(lead, cfg, "lead", "worker", "do it", item="T1", agent_id="h1")
    _push(repo)
    worker.append("item.completed", "T1", {})
    assert "completed" in HD.push(repo, EventLog(repo, "door", log_cfg=cfg.log), cfg, "lead")


def test_lines_that_concern_nobody_cost_no_whole_read(repo, clock, cost):
    other = _started(repo, cost)
    other.append("task.updated", "T1", {"title": "renamed"})
    other.append("item.started", "T1", {})
    EventLog(repo, "a-new-writer").append("session.started", "s1", {"tool": "x"})
    _rule(EventLog(repo, "lead"), "r-own")
    other.append("lesson.recorded", "L1", {"title": "t", "rule": "r", "why": "w"})
    before = SN.read(repo, "lead").mark
    assert _push(repo) == "" and cost == NOTHING
    assert SN.read(repo, "lead").mark > before  # and they are not looked at again


def test_a_rule_of_another_agent_is_said_once(repo, clock, cost):
    other = _started(repo, cost)
    _rule(other, "r-new")
    assert "r-new" in _push(repo) and cost["reads"] == 1
    assert _push(repo) == "" and cost["reads"] == 1


@pytest.mark.parametrize("launch", ["before the last look", "after the worker began"])
def test_the_master_of_a_lane_hears_of_its_steps(repo, clock, launch):
    """The launch note may lie before the lines that were appended, or come after the start."""
    lead, worker, cfg = EventLog(repo, "lead"), EventLog(repo, "worker"), Config.load(repo)
    worker.append("task.added", "T1", {"title": "one"})
    if launch == "before the last look":
        LD.record(lead, cfg, "lead", "worker", "do it", item="T1", agent_id="h1")
        _push(repo)
    else:
        _push(repo)
        worker.append("item.started", "T1", {})
        _push(repo)
        LD.record(lead, cfg, "lead", "worker", "do it", item="T1", agent_id="h1")
        assert "started" in _push(repo)
    worker.append("item.completed", "T1", {})
    assert "completed" in _push(repo)


def test_a_log_that_was_rewritten_or_lost_a_shard_is_read_whole(repo, clock, cost):
    other = _started(repo, cost)
    _rule(other, "r-new")
    raw = other.shard.read_bytes()
    other.shard.write_bytes(raw.replace(b'"one"', b'"another"'))  # the old end is no line's end
    assert "r-new" in _push(repo) and cost["reads"] == 1
    other.shard.rename(repo / "gone")
    EventLog(repo, "third").append("task.added", "T2", {"title": "two"})
    _push(repo)
    assert cost["reads"] == 2


def test_the_short_way_says_what_the_whole_read_says(tmp_path, clock, monkeypatch):
    """Random logs, two readers of each: one takes the short way, one may not."""
    rng, said, short = random.Random(11), 0, HD._nothing_for
    names = ("lead", "worker", "third")
    for n in range(12):
        repos = [tmp_path / f"{n}{way}" for way in "ab"]
        for r in repos:
            (r / ".ddflow").mkdir(parents=True)
        for step in range(14):
            who, k = rng.choice(names), rng.randrange(8)
            texts = []
            for r in repos:
                log, cfg = EventLog(r, who), Config.load(r)
                if k == 0:
                    _rule(log, f"r{step}", globs=["a/**"] if step % 2 else [])
                elif k == 1 and who != "worker":
                    LD.record(log, cfg, who, "worker", "do it", item="T1", agent_id=f"h{step}")
                elif k in (2, 3, 4):
                    log.append(("item.started", "item.completed", "session.ended")[k - 2], "T1", {})
                else:
                    log.append("task.updated", "T1", {"title": f"t{step}"})
                monkeypatch.setattr(
                    HD, "_nothing_for", short if r is repos[0] else lambda *a, **kw: None
                )
                texts.append(_push(r) if step % 3 else "")
            assert texts[0] == texts[1], (n, step)
            said += bool(texts[0])
    assert said > 10  # else it compared silence with silence
