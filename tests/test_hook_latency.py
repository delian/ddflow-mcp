"""The change feed's push, which every prompt and tool hook asks, is paid by what was appended and
not by the log (B-perf-hook-fast-path): the log is read whole only when a new line can concern
the reader. Counted, not timed."""

from __future__ import annotations

import random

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


def _started(repo):
    """A log with one other writer, and a reader who has looked."""
    other = EventLog(repo, "other")
    other.append("task.added", "T1", {"title": "one"})
    _push(repo)
    return other


def _rule(log, rid, **more):
    fields = {"title": f"rule {rid}", "enforcement": "block", **more}
    log.append("def.recorded", f"rule:{rid}", {"kind": "rule", "id": rid, "fields": fields})


def test_the_first_look_of_a_reader_reads_only_the_ends_of_the_shards(repo, clock, cost):
    other = EventLog(repo, "other")
    _rule(other, "r-old")
    assert _push(repo) == "" and cost == NOTHING
    assert _push(repo) == ""  # nothing from before it looked
    _rule(other, "r-new")
    text = _push(repo)
    assert "r-new" in text and "r-old" not in text


def test_lines_that_concern_nobody_cost_no_whole_read(repo, clock, cost):
    other = _started(repo)
    other.append("task.updated", "T1", {"title": "renamed"})
    other.append("item.started", "T1", {})
    EventLog(repo, "a-new-writer").append("session.started", "s1", {"tool": "x"})
    _rule(EventLog(repo, "lead"), "r-own")
    other.append("lesson.recorded", "L1", {"title": "t", "rule": "r", "why": "w"})
    before = SN.read(repo, "lead").mark
    assert _push(repo) == "" and cost == NOTHING
    assert SN.read(repo, "lead").mark > before  # and they are not looked at again


def test_a_rule_of_another_agent_is_said_once(repo, clock, cost):
    other = _started(repo)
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
    other = _started(repo)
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
