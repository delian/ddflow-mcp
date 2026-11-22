"""CL-run-events: a merge-queue entry's life is in the event log, so queue use and wait are
measurable: `queue.enqueued` -> `queue.started` -> `queue.finished` (landed) or `queue.parked`.

Before: the queue lived only in `.ddflow/local/mergequeue` (never committed), so the log could
not say how many items used it or how long they waited. Every event carries the item as its
subject plus ``seq`` and ``agent``; `started` the attempt number, `finished` the landed ``sha``
and `parked` its ``reason``.
"""

# ruff: noqa: F811  (fixtures imported from test_merge_queue)
from __future__ import annotations

import json

from conftest import run_cli
from test_merge_queue import _finish, _queue, proj  # noqa: F401

from ddflow.infra.log import EventLog

KINDS = ("queue.enqueued", "queue.started", "queue.finished", "queue.parked")


def _events(repo, item: str):
    return [e for e in EventLog(repo).read_all() if e.kind in KINDS and e.subject == item]


def test_enqueue_start_finish_emit_their_events_in_order(proj):
    _finish(proj, "T1")
    assert _queue(proj, "T1")[0] == 0
    assert [e.kind for e in _events(proj, "T1")] == ["queue.enqueued"]
    code, out, err = run_cli(proj, "--json", "queue", "run", agent="integrator")
    assert code == 0, out + err
    landed = json.loads(out)["processed"][0]["sha"]
    evs = _events(proj, "T1")
    assert [e.kind for e in evs] == ["queue.enqueued", "queue.started", "queue.finished"]
    enq, started, fin = (e.data for e in evs)
    assert enq["seq"] == started["seq"] == fin["seq"] and enq["agent"] == "t1"
    assert enq["item"] == started["item"] == fin["item"] == "T1", "the payload names the item too"
    assert started["attempt"] == 1
    assert fin["sha"] == landed and landed, "the finished event names the commit main moved to"
    assert fin["reason"] == "" and fin["took_s"] >= 0
    assert evs[0].ts <= evs[1].ts <= evs[2].ts


def test_a_parked_entry_emits_parked_with_its_reason_not_finished(proj):
    _finish(proj, "T1", "BAD\n")  # ci fails on it
    assert _queue(proj, "T1")[0] == 0
    code, out, err = run_cli(proj, "--json", "queue", "run", agent="integrator")
    assert code == 1, out + err
    evs = _events(proj, "T1")
    assert [e.kind for e in evs] == ["queue.enqueued", "queue.started", "queue.parked"]
    assert "ci" in evs[-1].data["reason"] and evs[-1].data["sha"] == ""


def test_an_already_queued_item_is_not_announced_twice(proj):
    _finish(proj, "T1")
    assert _queue(proj, "T1")[0] == 0
    assert _queue(proj, "T1")[0] == 0  # the same entry: nothing new entered the line
    assert [e.kind for e in _events(proj, "T1")] == ["queue.enqueued"]


def test_a_log_without_queue_events_still_reads(proj):
    """Old logs have none of these kinds: folding and `queue status` are unaffected."""
    _finish(proj, "T1")
    assert [e for e in EventLog(proj).read_all() if e.kind in KINDS] == []
    assert run_cli(proj, "queue", "status")[0] == 0
