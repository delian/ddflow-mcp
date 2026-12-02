"""The durable chain follows actual item completion through the lane ledger."""

from __future__ import annotations

import json

from conftest import run_cli

from ddflow.infra.log import EventLog


def _run(repo, *args, agent="controller"):
    code, out, err = run_cli(repo, *args, agent=agent)
    assert code == 0, out + err
    return out


def _assigned_lane(repo):
    data = json.loads(_run(repo, "--json", "lanes", "--all"))
    return next(lane for lane in data["lanes"] if lane["name"] == "delivery")


def test_completing_chain_items_records_and_projects_progress(repo):
    _run(repo, "init")
    # This test exercises the normal completion write, independent of the gate policy.
    with (repo / ".ddflow" / "config.toml").open("a") as config:
        config.write("\n[gates]\nrequire_outcome = false\nrequired = []\n")
        config.write("\n[agent]\nreviewer_family_must_differ = false\n")
    _run(repo, "task", "add", "First", "--title", "First test task", "--globs", "first.py")
    _run(
        repo,
        "task",
        "add",
        "Second",
        "--title",
        "Second test task",
        "--globs",
        "second.py",
        "--needs",
        "First",
    )
    _run(
        repo, "lanes", "assign", "delivery", "--items", "First,Second", "--handle", "native-handle"
    )
    assigned = _assigned_lane(repo)
    assert (assigned["controller"], assigned["handle"]) == ("controller", "native-handle")
    assert (assigned["chain"], assigned["cursor"], assigned["next_item"]) == (
        ["First", "Second"],
        0,
        "First",
    )

    _run(repo, "claim", "First", "--no-worktree", agent="delivery")
    _run(repo, "complete", "First", agent="delivery")

    advanced = _assigned_lane(repo)
    assert (advanced["cursor"], advanced["next_item"]) == (1, "Second")

    _run(repo, "claim", "Second", "--no-worktree", agent="delivery")
    _run(repo, "complete", "Second", agent="delivery")

    ended = _assigned_lane(repo)
    assert (ended["cursor"], ended["next_item"]) == (2, "")
    events = [
        event.kind
        for event in EventLog(repo).read_all()
        if event.subject == "delivery"
        and event.kind in ("lane.assigned", "lane.chain.advanced", "lane.chain.ended")
    ]
    assert events == ["lane.assigned", "lane.chain.advanced", "lane.chain.ended"]
