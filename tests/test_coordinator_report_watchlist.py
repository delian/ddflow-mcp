"""`coordinator-report --items ID,ID --merges N`: the hourly check as ONE call (CO-watchlist-report)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import tool_json

from ddflow.infra.log import EventLog
from ddflow.surfaces.mcp import Server


def _seed(repo):
    run_cli(repo, "init")
    for i in ("X", "Y", "Z"):
        run_cli(repo, "task", "add", i, "--title", f"{i} fixture", "--globs", f"{i.lower()}.py")
    assert run_cli(repo, "claim", "X", "--no-worktree", agent="holder")[0] == 0
    assert run_cli(repo, "approvals", "question", "which colour?", agent="holder")[0] == 0


def _data(repo, *extra):
    code, out, err = run_cli(repo, "coordinator-report", "--json", *extra)
    assert code == 0, (out, err)
    return json.loads(out)


def test_items_rows_carry_state_step_holder_heartbeat_and_unknown_is_named(repo):
    _seed(repo)
    d = _data(repo, "--since", "1h", "--items", "X,Y,NOPE")
    rows = {r["item"]: r for r in d["items"]}
    assert rows["X"]["holder"] == "holder" and rows["X"]["state"] == "running"
    assert rows["X"]["step"] and rows["X"]["heartbeat_age_s"] is not None
    assert rows["Y"]["holder"] == "" and rows["Y"]["heartbeat_age_s"] is None
    assert rows["NOPE"]["found"] is False
    # pending approvals only: the one question, never an answered one
    assert [a["id"] for a in d["approvals"]] and all(a.get("by") for a in d["approvals"])
    text = run_cli(repo, "coordinator-report", "--since", "1h", "--items", "X,NOPE")[1]
    assert "Watched items: 2" in text and "NOPE" in text and "unknown" in text


def test_no_items_means_no_items_part(repo):
    _seed(repo)
    assert _data(repo, "--since", "1h")["items"] is None


def test_merges_n_lists_the_last_n_whatever_the_window(repo):
    _seed(repo)
    log = EventLog(repo, "holder")
    for i, sha in (("X", "aaaaaaaaaaaa11"), ("Y", "bbbbbbbbbbbb22"), ("Z", "cccccccccccc33")):
        log.append("worktree.merged", i, {"sha": sha})
    import time

    time.sleep(2)  # the merges now lie OUTSIDE a 1 s window: the last N is not the window's
    d = _data(repo, "--since", "1s", "--merges", "2")
    assert [(m["item"], m["sha"]) for m in d["merges"]] == [
        ("Y", "bbbbbbbbbbbb"),
        ("Z", "cccccccccccc"),
    ]


def test_watchlist_text_stays_under_the_line_cap(repo):
    _seed(repo)
    ids = ",".join(f"N{i}" for i in range(40))
    text = run_cli(repo, "coordinator-report", "--since", "1h", "--items", ids, "--lines", "30")[1]
    assert len(text.strip().splitlines()) <= 30, text


def test_items_cap_is_bounded_by_rows(repo):
    _seed(repo)
    ids = ",".join(f"N{i}" for i in range(40))
    d = _data(repo, "--since", "1h", "--items", ids, "--rows", "5")
    assert len(d["items"]) == 6 and d["items"][-1].get("skipped")


def test_same_data_over_mcp(repo):
    _seed(repo)
    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_view",
                "arguments": {
                    "action": "coordinator_report",
                    "since": "1h",
                    "items": "X",
                    "merges": 1,
                },
            },
        }
    )
    body = tool_json(reply["result"])
    assert [r["item"] for r in body["items"]] == ["X"]


def test_a_pending_command_approval_on_a_watched_item_is_listed(repo):
    _seed(repo)
    run_cli(repo, "gate", "record", "Y", "critic", "--outcome", "failed", "--reason", "p")
    code, out, err = run_cli(
        repo, "approvals", "request", "gate.skip.failed_review", "--item", "Y", "--target", "critic", "--reason", "needs a person",
        agent="holder",
    )  # fmt: skip
    assert code in (0, 3), (out, err)
    rows = {r["item"]: r for r in _data(repo, "--since", "1h", "--items", "Y,X")["items"]}
    assert rows["Y"]["approvals"], rows["Y"]
    ask = run_cli(repo, "approvals", "question", "which?", "--item", "X", agent="holder")
    assert ask[0] == 0, ask
    again = {r["item"]: r for r in _data(repo, "--since", "1h", "--items", "X")["items"]}
    # X's own questions ride on X: the _seed one and this one
    assert len(again["X"]["approvals"]) == len(rows["X"]["approvals"]) + 1, (again["X"], rows["X"])


def test_the_cut_row_says_how_many_more_and_merge_is_structured(repo):
    _seed(repo)
    EventLog(repo, "holder").append("worktree.merged", "Z", {"sha": "cccccccccccc33"})
    ids = ",".join(["Z"] + [f"N{i}" for i in range(40)])
    d = _data(repo, "--since", "1h", "--items", ids, "--rows", "5")
    assert d["items"][0]["merge_sha"] == "cccccccccccc" and d["items"][0]["merged_at"]
    assert "+31 more" in d["items"][-1]["item"], d["items"][-1]


# -- a cut keeps the newest merges (Bf3be96e685) ------------------------------------------------


def _merged(repo, n):
    log = EventLog(repo, "holder")
    for i in range(n):
        log.append("worktree.merged", f"T{i:02}", {"sha": f"{i:02}" * 7})


@pytest.mark.parametrize("window", [("--merges", "20"), ()])
def test_a_cut_list_of_merges_keeps_the_newest_and_counts_the_older(repo, window):
    _seed(repo)
    _merged(repo, 30)
    text = run_cli(repo, "coordinator-report", "--since", "1h", *window, "--lines", "24")[1]
    part = text.partition("Merged: ")[2].splitlines()
    shown = [ln.split()[0] for ln in part[2:] if ln.startswith("  T")]
    left = int(part[0]) - len(shown)
    assert shown and shown[-1] == "T29" and shown == sorted(shown), text
    assert left > 0 and part[1] == f"  +{left} older", text


# -- the step is the one `show` names (Bf1f2231931) ---------------------------------------------


def test_a_documents_only_item_has_the_step_that_show_names(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "D", "--title", "guide", "--globs", "docs/**")
    code, out, err = run_cli(repo, "--json", "claim", "D", agent="holder")
    assert code == 0, err
    tree = json.loads(out)["worktree"]
    (Path(tree) / "docs").mkdir(exist_ok=True)
    (Path(tree) / "docs" / "x.md").write_text("words\n")
    for args in (("add", "docs/x.md"), ("commit", "-qm", "docs: x")):
        subprocess.run(["git", "-C", tree, *args], check=True)
    steps = []
    for gate in ("", "rules", "implement"):
        if gate:
            code, out, err = run_cli(
                repo, "gate", "record", "D", gate, "--outcome", "passed", "--evidence", "done",
                agent="holder",
            )  # fmt: skip
            assert code == 0, err
        row = json.loads(run_cli(repo, "show", "D", "--compact", "--json")[1])
        want = row["items"][0]["step"] if "items" in row else row["step"]
        d = _data(repo, "--since", "1h", "--items", "D")
        assert d["items"][0]["step"] == want
        assert [r["step"] for r in d["lanes"]["live"]] == [want]
        assert "research" not in d["running"][0]["pending"], "not in this item's pipeline"
        steps.append(want)
    assert len(set(steps)) == 3 and "research" not in steps, steps


def _docs_item(repo, name, agent):
    run_cli(repo, "task", "add", name, "--title", f"{name} guide", "--globs", f"docs/{name}/**")
    code, out, err = run_cli(repo, "--json", "claim", name, agent=agent)
    assert code == 0, err
    page = Path(json.loads(out)["worktree"]) / "docs" / name / "x.md"
    page.parent.mkdir(parents=True)
    page.write_text("words\n")
    for args in (("add", "docs"), ("commit", "-qm", "docs: x")):
        subprocess.run(["git", "-C", str(page.parents[2]), *args], check=True)


def test_a_gate_that_is_running_stays_the_step_of_its_lane(repo):
    run_cli(repo, "init")
    _docs_item(repo, "D", "holder")
    EventLog(repo, "holder").append("gate.started", "D", {"gate": "research"})
    d = _data(repo, "--since", "1h", "--items", "D")
    assert [r["step"] for r in d["lanes"]["live"]] == ["research"]
    assert d["items"][0]["step"] == "rules"


def test_each_item_is_read_once_and_the_lanes_over_the_bound_are_named(repo, monkeypatch):
    from ddflow.adapters.clock import DEFAULT as CLOCK
    from ddflow.api._base import _load
    from ddflow.api.reporting import delta_sections as DS
    from ddflow.services.lanes import report as R

    run_cli(repo, "init")
    for n in range(4):
        _docs_item(repo, f"D{n}", f"holder{n}")
    log, cfg, st = _load(repo, "")
    ctx = DS.DeltaContext(repo=repo, log=log, cfg=cfg, st=st, now=CLOCK.wall(), since=0.0)
    read = []
    monkeypatch.setattr(
        R, "changed_paths", lambda root, it: read.append(it.id) or [f"docs/{it.id}/x.md"]
    )
    d = R.collect(ctx, {"lanes": DS._lanes}, 5, ["D0", "D1", "D2", "D3"])
    assert sorted(read) == ["D0", "D1", "D2", "D3"]
    assert {r["step"] for r in d["lanes"]["live"]} == {"rules"} and d["unreadable"] == []
    monkeypatch.setattr(R, "GIT_PER_ROW", 1)
    d = R.collect(ctx, {"lanes": DS._lanes}, 2)
    assert sorted(r["step"] for r in d["lanes"]["live"]) == ["research"] * 2 + ["rules"] * 2
    assert "2 lane(s) over the bound" in d["unreadable"][0]["reason"]
