"""`ddflow coordinator-report`: the hourly check as one bounded read (AA-coordinator-report)."""

from __future__ import annotations

from types import SimpleNamespace

from conftest import run_cli
from helpers import commit, tool_json

from ddflow.infra.log import EventLog
from ddflow.services.lanes import report as LR
from ddflow.surfaces.mcp import Server
from ddflow.surfaces.tools.family_schema import family_listing


def _seed(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "X", "--title", "X fixture", "--globs", "f.py")
    assert run_cli(repo, "claim", "X", "--no-worktree", agent="holder")[0] == 0
    code, out, err = run_cli(
        repo, "bug", "found", "--summary", "boom", "--severity", "high", "--no-task"
    )
    assert code == 0, (out, err)
    assert (
        run_cli(repo, "approvals", "question", "which colour?\nPlease answer", agent="holder")[0]
        == 0
    )


def _data(repo, *extra):
    code, out, err = run_cli(repo, "coordinator-report", "--json", *extra)
    assert code == 0, (out, err)
    import json

    return json.loads(out)


def test_report_covers_every_part(repo):
    _seed(repo)
    d = _data(repo, "--since", "1h")
    assert [r["item"] for r in d["running"]] == ["X"]
    assert d["running"][0]["holder"] == "holder"
    assert d["running"][0]["pending"], "unrecorded gates are pending"
    assert [b["severity"] for b in d["bugs"]] == ["high"]
    assert len(d["approvals"]) == 1 and d["approvals"][0]["by"] == "holder"
    assert any(ln["name"] == "holder" for ln in d["lanes"]["live"])
    assert d["main"]
    assert d["unreadable"] == []


def test_since_excludes_earlier_bugs(repo):
    _seed(repo)
    from ddflow.adapters.clock import DEFAULT as CLOCK
    from ddflow.core import clock

    mark = clock.iso_at(CLOCK.wall() + 3600)
    assert _data(repo, "--since", "2020-01-01")["bugs"]
    # a time in the future is refused, not an empty report
    code, _, _err = run_cli(repo, "coordinator-report", "--since", mark)
    assert code != 0


def test_merges_since_are_listed(repo):
    _seed(repo)
    EventLog(repo, "holder").append("worktree.merged", "X", {"sha": "abcdef1234567890"})
    d = _data(repo, "--since", "1h")
    row = next(m for m in d["merges"] if m["item"] == "X")
    assert row["sha"] == "abcdef123456"


def test_text_is_bounded_and_says_what_was_cut(repo):
    _seed(repo)
    text = run_cli(repo, "coordinator-report", "--since", "1h")[1]
    assert len(text.splitlines()) < 60
    assert "Could not read: nothing" in text
    short = run_cli(repo, "coordinator-report", "--since", "1h", "--lines", "5")[1]
    assert len(short.strip().splitlines()) == 5 and "more lines" in short


def test_an_unreadable_part_is_named_not_empty():
    def boom(ctx):
        raise OSError("disk")

    ctx = SimpleNamespace(since=0.0, now=10.0, cfg=SimpleNamespace(delta=SimpleNamespace(rows=3)))
    data = LR.collect(ctx, {"lanes": boom})
    # running/merges fail on the bare ctx too: all are named
    names = {b["part"] for b in data["unreadable"]}
    assert "lanes" in names
    text = LR.render(data)
    assert "Lanes: unreadable" in text and "lanes (OSError: disk)" in text


def test_render_cuts_a_long_part():
    data = {
        "since": "s",
        "now": "n",
        "lanes": None,
        "main": "m",
        "approvals": [],
        "running": [],
        "bugs": [{"severity": "low", "id": f"B{i}", "title": "t"} for i in range(30)],
        "merges": [],
        "unreadable": [],
    }
    text = LR.render(data)
    assert "+18 more" in text


def test_mcp_door_is_a_view_action_not_a_new_tool(repo):
    _seed(repo)
    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_view",
                "arguments": {"action": "coordinator_report", "since": "1h"},
            },
        }
    )
    body = tool_json(reply["result"])
    assert body["running"][0]["item"] == "X"
    listed = {t["name"]: t for t in family_listing()}
    assert "ddflow_coordinator_report" not in listed
    enum = listed["ddflow_view"]["inputSchema"]["properties"]["action"]["enum"]
    assert "coordinator_report" in enum


def test_multiline_titles_stay_one_line_each():
    data = {
        "since": "s",
        "now": "n",
        "lanes": None,
        "main": "m\nm",
        "approvals": [],
        "running": [],
        "bugs": [{"severity": "low", "id": "B1", "title": "x\n" * 100}],
        "merges": [],
        "unreadable": [],
    }
    assert len(LR.render(data).strip().splitlines()) < 20


def test_running_items_over_the_cap_are_not_inspected_and_say_so(repo):
    _seed(repo)
    run_cli(repo, "task", "add", "Y", "--title", "Y fixture", "--globs", "g.py")
    assert run_cli(repo, "claim", "Y", "--no-worktree", agent="other")[0] == 0
    d = _data(repo, "--since", "1h", "--rows", "1")
    assert [bool(r.get("skipped")) for r in d["running"]] == [False, True]


def test_a_remerged_item_moves_to_its_last_merge(repo):
    _seed(repo)
    run_cli(repo, "task", "add", "Y", "--title", "Y fixture", "--globs", "g.py")
    log = EventLog(repo, "holder")
    log.append("worktree.merged", "X", {"sha": "aaaaaaaaaaaa"})
    log.append("worktree.merged", "Y", {"sha": "bbbbbbbbbbbb"})
    log.append("worktree.merged", "X", {"sha": "cccccccccccc"})
    got = _data(repo, "--since", "1h")["merges"]
    assert [m["item"] for m in got if not m["item"].startswith("git:")] == ["Y", "X"]


def test_the_unreadable_line_survives_a_cut():
    data = {
        "since": "s",
        "now": "n",
        "lanes": None,
        "main": "",
        "approvals": [],
        "running": [],
        "bugs": [],
        "merges": [],
        "unreadable": [{"part": "merges", "reason": "disk"}],
    }
    text = LR.render(data, max_lines=5).strip().splitlines()
    assert len(text) == 5 and text[-1].startswith("Could not read: merges")
    assert "Main: unreadable" not in "\n".join(text)


def test_a_direct_git_commit_is_listed_but_event_commits_are_not(repo):
    _seed(repo)
    commit(repo, {"direct.txt": "x\n"}, "direct work")
    rows = _data(repo, "--since", "1h")["merges"]
    items = [r["item"] for r in rows]
    assert "git: direct work" in items
    commit(repo, {".ddflow/events/zz-test.jsonl": "{}\n"}, "events: only")
    items = [r["item"] for r in _data(repo, "--since", "1h")["merges"]]
    assert not any("events: only" in i for i in items)


def test_an_event_merge_and_its_git_commit_are_one_row(repo):
    _seed(repo)
    full = commit(repo, {"f.py": "y\n"}, "land X")
    EventLog(repo, "holder").append("worktree.merged", "X", {"sha": full})
    rows = _data(repo, "--since", "1h")["merges"]
    assert not any(r["item"] == "git: land X" for r in rows)
    assert sum(1 for r in rows if r["item"] == "X") == 1


def test_line_and_row_limits_are_clamped():
    data = {
        "since": "s",
        "now": "n",
        "lanes": None,
        "main": "m",
        "approvals": [],
        "running": [],
        "bugs": [],
        "merges": [],
        "unreadable": [],
    }
    for n in (1, 2, 3, 5):
        assert len(LR.render(data, max_lines=n).strip().splitlines()) <= n


def test_a_negative_row_cap_never_means_unbounded(repo):
    _seed(repo)
    run_cli(repo, "task", "add", "Y", "--title", "Y fixture", "--globs", "g.py")
    assert run_cli(repo, "claim", "Y", "--no-worktree", agent="other")[0] == 0
    d = _data(repo, "--since", "1h", "--rows", "-3")
    assert [bool(r.get("skipped")) for r in d["running"]] == [False, True]


def test_long_parts_shrink_so_a_later_part_survives_the_line_limit():
    data = {
        "since": "s",
        "now": "n",
        "lanes": None,
        "main": "m",
        "approvals": [],
        "running": [],
        "bugs": [{"severity": "low", "id": f"B{i}", "title": "t"} for i in range(40)],
        "merges": [{"item": "X", "sha": "abc", "at": "t", "by": ""}],
        "unreadable": [],
    }
    text = LR.render(data, max_lines=16)
    assert "X abc" in text and len(text.strip().splitlines()) <= 16
    assert len(LR.render(data, max_lines=1).strip().splitlines()) == 1


def test_the_running_heading_counts_the_items_not_inspected_too(repo):
    _seed(repo)
    run_cli(repo, "task", "add", "Y", "--title", "Y fixture", "--globs", "g.py")
    run_cli(repo, "task", "add", "Z", "--title", "Z fixture", "--globs", "h.py")
    assert run_cli(repo, "claim", "Y", "--no-worktree", agent="o1")[0] == 0
    assert run_cli(repo, "claim", "Z", "--no-worktree", agent="o2")[0] == 0
    text = run_cli(repo, "coordinator-report", "--since", "1h", "--rows", "1")[1]
    assert "Running items: 3" in text and "not inspected (over the row cap): " in text


def test_a_huge_row_cap_does_not_make_the_shrink_loop_long():
    data = {
        "since": "s",
        "now": "n",
        "lanes": None,
        "main": "m",
        "approvals": [],
        "running": [],
        "bugs": [{"severity": "low", "id": f"B{i}", "title": "t"} for i in range(80)],
        "merges": [],
        "unreadable": [],
    }
    assert len(LR.render(data, 60, cap_each=10**9).strip().splitlines()) <= 60


def test_running_items_come_before_bugs_and_merges(repo):
    _seed(repo)
    text = run_cli(repo, "coordinator-report", "--since", "1h")[1]
    assert text.index("Running items") < text.index("New bugs") < text.index("Merged")
    assert text.index("Waiting for a person") < text.index("Running items")


def test_git_history_cut_is_named_only_when_something_was_left_out(repo):
    _seed(repo)
    for i in range(9):
        commit(repo, {f"c{i}.txt": "x\n"}, f"c{i}")
    # --rows 1 reads at most 8 commits: init + 9 commits is more than that
    cut = _data(repo, "--since", "1h", "--rows", "1")["merges"]
    assert [m for m in cut if m.get("cut")]
    wide = _data(repo, "--since", "1h", "--rows", "50")["merges"]
    assert not [m for m in wide if m.get("cut")]
    # a cut note survives an event merge with a sha (no prefix dedupe on it)
    EventLog(repo, "holder").append("worktree.merged", "X", {"sha": "abcdef1234567890"})
    cut = _data(repo, "--since", "1h", "--rows", "1")["merges"]
    items = [m["item"] for m in cut]
    assert cut[-1].get("cut") and "X" in items[:-1], items
    text = run_cli(repo, "coordinator-report", "--since", "1h", "--rows", "1")[1]
    assert "older not listed" in text


def test_a_very_long_part_renders_in_few_rebuilds():
    data = {
        "since": "s",
        "now": "n",
        "lanes": None,
        "main": "m",
        "approvals": [],
        "running": [],
        "bugs": [{"severity": "low", "id": f"B{i}", "title": "t"} for i in range(20000)],
        "merges": [],
        "unreadable": [],
    }
    assert len(LR.render(data, 60, cap_each=10**9).strip().splitlines()) <= 60


def test_a_question_shows_its_own_words_on_one_line(repo):
    _seed(repo)
    text = run_cli(repo, "coordinator-report", "--since", "1h")[1]
    assert "which colour?" in text
    line = next(ln for ln in text.splitlines() if "which colour?" in ln)
    assert "question by holder" in line and line.endswith("which colour? Please answer"), line


def test_an_off_pipeline_failed_gate_is_counted(repo):
    _seed(repo)
    EventLog(repo, "holder").append(
        "gate.failed", "X", {"gate": "zz_off_pipeline", "reason": "r", "evidence": {}}
    )
    row = _data(repo, "--since", "1h")["running"][0]
    assert any(g["gate"] == "zz_off_pipeline" for g in row["gates"]), row
    assert row["failed"] >= 1


def test_lanes_alone_are_not_squeezed_to_one_row():
    lane = {
        "state": "working",
        "name": "n",
        "item": "i",
        "step": "s",
        "for_s": 60.0,
    }
    data = {
        "since": "s",
        "now": "n",
        "lanes": {
            "live": [dict(lane, name=f"n{i}") for i in range(5)],
            "stale": [],
            "stopped_unfinished": [],
            "finished": {},
        },
        "main": "m",
        "approvals": [],
        "running": [],
        "bugs": [],
        "merges": [],
        "unreadable": [],
    }
    assert "+4 more" not in LR.render(data)


def test_event_and_git_merges_interleave_by_time_and_a_remerge_hides_its_old_commit(repo):
    _seed(repo)
    first = commit(repo, {"a.txt": "1\n"}, "first landing")
    second = commit(repo, {"b.txt": "2\n"}, "second landing")
    log = EventLog(repo, "holder")
    log.append("worktree.merged", "X", {"sha": first})
    log.append("worktree.merged", "X", {"sha": second})
    rows = _data(repo, "--since", "1h")["merges"]
    assert [r["item"] for r in rows].count("X") == 1
    assert next(r for r in rows if r["item"] == "X")["sha"] == second[:12]
    assert not any(r["item"] in ("git: first landing", "git: second landing") for r in rows)
    ats = [r["at"] for r in rows if r["at"]]
    assert ats == sorted(ats)


def test_a_git_failure_keeps_the_event_merges_and_names_the_loss(repo, monkeypatch):
    _seed(repo)
    EventLog(repo, "holder").append("worktree.merged", "X", {"sha": "abcdef1234567890"})

    def broken(ctx, limit):
        raise OSError("no git")

    monkeypatch.setattr(LR, "_git_landings", broken)
    ctx = SimpleNamespace(
        since=0.0,
        recent=[
            SimpleNamespace(
                kind="worktree.merged",
                subject="X",
                data={"sha": "abcdef1234567890"},
                ts="2026-01-01T00:00:00Z",
                agent="a",
            )
        ],
    )
    bad: list[dict[str, str]] = []
    rows = LR.merges(ctx, 1, bad)
    assert [r["item"] for r in rows] == ["X"]
    assert bad and bad[0]["part"] == "git merges"


def test_a_negative_line_limit_is_clamped(repo):
    _seed(repo)
    text = run_cli(repo, "coordinator-report", "--since", "1h", "--lines", "-4")[1]
    assert len(text.strip().splitlines()) == 1


def _ctx_with_leases(repo, n):
    from ddflow.adapters.clock import DEFAULT as CLOCK
    from ddflow.api._base import _load
    from ddflow.api.reporting import delta_sections as DS

    run_cli(repo, "init")
    for i in range(n):
        run_cli(repo, "task", "add", f"T{i}", "--title", "t", "--globs", f"f{i}.py")
        assert run_cli(repo, "claim", f"T{i}", "--no-worktree", agent=f"a{i}")[0] == 0
    log, cfg, st = _load(repo, "")
    return DS.DeltaContext(repo=repo, log=log, cfg=cfg, st=st, now=CLOCK.wall(), since=0.0)


def test_collect_with_no_row_count_inspects_at_most_the_default(repo, monkeypatch):
    ctx = _ctx_with_leases(repo, 4)
    seen = []
    real = LR.gate_rows
    monkeypatch.setattr(LR, "gate_rows", lambda c, i, own: (seen.append(i), real(c, i, own))[1])
    monkeypatch.setattr(ctx.cfg.delta, "rows", 2)
    data = LR.collect(ctx, {}, 0)
    assert len(seen) == 2
    assert [bool(r.get("skipped")) for r in data["running"]] == [False, False, True]
    assert data["running"][-1]["count"] == 2


def test_git_only_landing_sorts_between_two_event_landings(monkeypatch):
    def ev(subject, ts, sha):
        return SimpleNamespace(
            kind="worktree.merged", subject=subject, data={"sha": sha}, ts=ts, agent="a"
        )

    git = [{"item": "git: middle", "sha": "9999999", "at": "2026-01-01T00:00:10Z", "by": ""}]
    monkeypatch.setattr(LR, "_git_landings", lambda ctx, limit: git)
    ctx = SimpleNamespace(
        since=0.0,
        recent=[
            ev("A", "2026-01-01T00:00:00Z", "aaaaaaaaaaaaaaaa"),
            ev("B", "2026-01-01T00:00:20Z", "bbbbbbbbbbbbbbbb"),
        ],
    )
    assert [r["item"] for r in LR.merges(ctx, 1)] == ["A", "git: middle", "B"]


def test_a_git_failure_with_no_event_merges_is_unreadable_not_none(monkeypatch):
    def broken(ctx, limit):
        raise OSError("no git")

    monkeypatch.setattr(LR, "_git_landings", broken)
    data = LR.collect(SimpleNamespace(since=0.0, now=1.0, recent=[]), {"x": lambda c: None}, 1)
    assert data["merges"] is None
    assert any(b["part"] == "merges" for b in data["unreadable"])
    assert "Merged: unreadable" in LR.render(data)


def test_a_commit_of_events_and_blobs_only_is_not_a_landing(repo):
    _seed(repo)
    commit(repo, {}, "settle everything else")  # sweep up files the seed left untracked
    commit(
        repo,
        {".ddflow/events/zz.jsonl": "{}\n", ".ddflow/blobs/ab/zz.json": "{}\n"},
        "bookkeeping only",
    )
    commit(repo, {"real.txt": "x\n", ".ddflow/events/zz2.jsonl": "{}\n"}, "mixed work")
    items = [r["item"] for r in _data(repo, "--since", "1h")["merges"]]
    assert "git: mixed work" in items
    assert not any("bookkeeping only" in i for i in items), items


def test_the_default_lines_and_window_come_from_config(repo, monkeypatch):
    _seed(repo)
    monkeypatch.setenv("DDFLOW_DELTA_COORDINATOR_LINES", "4")
    text = run_cli(repo, "coordinator-report")[1]
    assert len(text.strip().splitlines()) == 4
    monkeypatch.delenv("DDFLOW_DELTA_COORDINATOR_LINES")
    monkeypatch.setenv("DDFLOW_DELTA_COORDINATOR_SINCE", "2020-01-01")
    assert _data(repo)["since"].startswith("2020-01-01")


def test_merges_without_a_collector_raises_on_a_git_failure(monkeypatch):
    def broken(ctx, limit):
        raise OSError("no git")

    monkeypatch.setattr(LR, "_git_landings", broken)
    ev = SimpleNamespace(
        kind="worktree.merged",
        subject="X",
        data={"sha": "a" * 16},
        ts="2026-01-01T00:00:00Z",
        agent="a",
    )
    import pytest

    with pytest.raises(OSError):
        LR.merges(SimpleNamespace(since=0.0, recent=[ev]), 1)
