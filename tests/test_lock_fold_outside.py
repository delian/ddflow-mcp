"""Lock contention: a write that decides from a fold must not hold events.lock across a
SECOND fold when the log moved during the first (measured: holds of 4-13 s on a big log)."""

import json
import multiprocessing as mp
import time
from pathlib import Path

from ddflow.infra import fsio
from ddflow.infra.log import EventLog


def _lock_is_free(log: EventLog) -> bool:
    try:
        with fsio.file_lock(log.lock_path, 0, poll_s=0.01):
            return True
    except fsio.LockTimeout:
        return False


def test_a_moved_log_is_refolded_outside_the_lock(tmp_path):
    log = EventLog(tmp_path, "me")
    other = EventLog(tmp_path, "other")
    free_during_fold: list[bool] = []

    def decide() -> int:
        free_during_fold.append(_lock_is_free(log))
        if len(free_during_fold) == 1:
            other.append("task.added", "t1", {"title": "raced in"})  # the log moves mid-fold
        return len(free_during_fold)

    with log.decide_then_append(decide) as decided:
        assert decided == 2  # judged on a fold that saw the raced write
        assert not _lock_is_free(log)  # and the append lands under the lock
        log.append("task.added", "t2", {"title": "mine"})
    # the second fold ran with the lock FREE: before the fix it ran inside it
    assert free_during_fold == [True, True]


def test_the_last_try_folds_inside_the_lock(tmp_path):
    log = EventLog(tmp_path, "me")
    other = EventLog(tmp_path, "other")
    log._fold_retries = 1
    seen: list[bool] = []

    def decide() -> int:
        seen.append(_lock_is_free(log))
        other.append("task.added", f"t{len(seen)}", {"title": "again"})  # moves every time
        return len(seen)

    with log.decide_then_append(decide):
        pass
    # one optimistic retry outside, then the guaranteed one inside the lock
    assert seen == [True, True, False]


def test_an_uncontended_write_never_reads_the_retry_budget(tmp_path, monkeypatch):
    log = EventLog(tmp_path, "me")

    def _no_config_read():
        raise AssertionError("the budget was read although the log did not move")

    monkeypatch.setattr(log, "_fold_retry_budget", _no_config_read)
    with log.decide_then_append(lambda: 1) as decided:
        log.append("task.added", "t1", {"title": "alone"})
    assert decided == 1


def test_zero_retries_is_the_old_behaviour(tmp_path):
    log = EventLog(tmp_path, "me")
    other = EventLog(tmp_path, "other")
    log._fold_retries = 0
    seen: list[bool] = []

    def decide() -> int:
        seen.append(_lock_is_free(log))
        if len(seen) == 1:
            other.append("task.added", "t1", {"title": "raced in"})
        return len(seen)

    with log.decide_then_append(decide):
        pass
    assert seen == [True, False]


def _writer(root: str, name: str, n: int) -> None:
    log = EventLog(Path(root), name, lock_timeout_s=120)
    for i in range(n):

        def decide() -> int:
            time.sleep(0.05)  # a slow fold
            return 0

        with log.decide_then_append(decide):
            log.append("task.added", f"{name}-{i}", {"title": "x"})


def test_concurrent_slow_folders_lose_no_write_and_keep_the_clock_ordered(tmp_path):
    writers, each = 6, 6
    ctx = mp.get_context("spawn")
    procs = [
        ctx.Process(target=_writer, args=(str(tmp_path), f"w{k}", each)) for k in range(writers)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(180)
        assert p.exitcode == 0
    events = [e for e in EventLog(tmp_path, "reader").read_all() if e.kind == "task.added"]
    assert len(events) == writers * each  # every write landed
    lamports = [e.lamport for e in events]
    assert len(set(lamports)) == len(lamports)  # one clock value per write
    # each writer's shard is in append order, so its own clock values must only go up: a
    # lamport stamped when the fold was made (outside the lock) rather than at the append
    # would land out of order here. (`read_all` sorts by lamport, so it cannot show this.)
    for k in range(writers):
        shard = (tmp_path / ".ddflow" / "events" / f"w{k}.jsonl").read_text(encoding="utf-8")
        own = [json.loads(line)["lamport"] for line in shard.splitlines() if line.strip()]
        assert own == sorted(own) and len(own) >= each
