"""`ddflow show ID...` and `--compact`: several ids from ONE load of the queue (AE-show-many-compact)."""

from __future__ import annotations

import json

from conftest import run_cli

from ddflow.api.reporting import records


def _queue(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "first", "--globs", "a.py")
    run_cli(repo, "task", "add", "T2", "--title", "second", "--globs", "b.py", "--needs", "T1")
    run_cli(repo, "task", "add", "T3", "--title", "third", "--globs", "c.py")


def test_compact_rows_for_three_ids_and_an_unknown_one(repo):
    _queue(repo)
    code, out, err = run_cli(repo, "show", "--compact", "T1", "T2", "T3", "NOPE")
    assert code == 0, err
    rows = out.strip().splitlines()
    assert len(rows) == 4, out
    assert rows[0].startswith("T1 [task] open") and "holder=-" in rows[0], rows[0]
    assert "needs=T1" in rows[1], rows[1]
    assert rows[3] == "NOPE UNKNOWN", rows[3]


def test_json_many_reports_missing_and_one_id_stays_unchanged(repo):
    _queue(repo)
    code, out, err = run_cli(repo, "--json", "show", "--compact", "T1", "T2", "NOPE")
    assert code == 0, err
    body = json.loads(out)
    assert body["missing"] == ["NOPE"] and body["count"] == 3
    assert body["items"][1]["needs"] == ["T1"] and body["items"][0]["step"]
    # a single id without --compact is the old whole-item show
    assert json.loads(run_cli(repo, "--json", "show", "T1")[1])["id"] == "T1"


def test_three_ids_cost_one_queue_load(repo, monkeypatch):
    _queue(repo)
    real, calls = records._load, []

    def counting(*a, **k):
        calls.append(a)
        return real(*a, **k)

    monkeypatch.setattr(records, "_load", counting)
    out = records.show_many(repo, ["T1", "T2", "T3"], compact=True)
    assert out.exit == 0 and out.data["item"]["count"] == 3
    assert len(calls) == 1, calls


def test_many_rows_keep_gates_and_text_costs_one_load(repo, monkeypatch):
    _queue(repo)
    out = records.show_many(repo, ["T1", "T2"])
    assert out.data["item"]["items"][0]["gates"]["pipeline"]
    real, calls = records._load, []
    monkeypatch.setattr(records, "_load", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    from types import SimpleNamespace

    from ddflow.surfaces.commands import reporting as CR

    ctx = SimpleNamespace(repo=repo, json=False, requested_agent="", cfg=None)
    a = SimpleNamespace(id="T1", ids=["T2", "T3"], compact=False, history=False)
    assert CR.cmd_show(a, ctx) == 0
    assert len(calls) == 1, calls
