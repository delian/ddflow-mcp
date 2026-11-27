"""The stop protocol: an agent leaves with its work saved and no item RUNNING (B-hy-stop-protocol)."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import pass_pipeline, run_cli

from ddflow.api import lifecycle as A
from ddflow.api.lifecycle import leaving as P
from ddflow.api.lifecycle.brief import _paused_block, _shortened
from ddflow.config import Config
from ddflow.core import outcome as O
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.surfaces.mcp import Server

ROOT = Path(__file__).resolve().parents[1]
AGENT, OTHER = "lane-a", "lane-b"
NOTE = "tests pass, next: wire the CLI"


def _item(repo, item="T1"):
    return fold(EventLog(repo).read_all(), strict=False).items[item]


def _kinds(repo, item="T1"):
    return [e.kind for e in EventLog(repo).read_all() if e.subject == item]


def _git(tree, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(tree), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _as(repo, agent, *argv):
    return run_cli(repo, "--agent", agent, *argv)


def _claimed(repo, item="T1", agent=AGENT, globs="a.py,b.py") -> Path:
    """``item`` claimed by ``agent``; its worktree."""
    if not (repo / ".ddflow").is_dir():
        assert run_cli(repo, "init")[0] == 0
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "adopt")
    assert run_cli(repo, "task", "add", item, "--title", item, "--globs", globs)[0] == 0
    code, out, err = _as(repo, agent, "--json", "claim", item)
    assert code == 0, out + err
    return Path(json.loads(out)["worktree"])


def _with_commit(tree: Path, name="a.py") -> None:
    (tree / name).write_text("x = 1\n")
    _git(tree, "add", name)
    _git(tree, "commit", "-qm", f"work on {name}")


# -- pause ----------------------------------------------------------------------------


def test_pause_commits_the_work_and_hands_the_item_back(repo):
    tree = _claimed(repo)
    _with_commit(tree)
    (tree / "a.py").write_text("x = 2\n")  # a tracked edit
    (tree / "b.py").write_text("y = 1\n")  # a new file nobody staged
    head = _git(tree, "rev-parse", "HEAD")

    code, out, err = _as(repo, AGENT, "--json", "pause", "T1", "--note", NOTE)
    assert code == 0, out + err
    body = json.loads(out)
    it = _item(repo)

    assert it.state == "open" and it.lease is None
    assert sorted(body["committed"]) == ["a.py", "b.py"] and body["uncommitted"] == []
    assert _git(tree, "status", "--porcelain") == ""  # saved, none discarded
    assert _git(tree, "rev-parse", "HEAD^") == head  # on the item's branch, one commit on
    assert _git(tree, "rev-parse", "--abbrev-ref", "HEAD") == it.branch
    assert (tree / "b.py").read_text() == "y = 1\n"
    assert it.paused["note"] == NOTE and it.paused["by"] == AGENT
    assert it.paused["sha"] == _git(tree, "rev-parse", "HEAD")


def test_the_wip_commit_message_is_the_knob(repo):
    tree = _claimed(repo)
    (tree / "a.py").write_text("x = 2\n")
    assert (
        run_cli(repo, "config", "--set", "lease.pause_commit_message", "checkpoint {item}")[0] == 0
    )
    assert _as(repo, AGENT, "pause", "T1", "--note", NOTE)[0] == 0
    assert _git(tree, "log", "-1", "--format=%s") == "checkpoint T1"


def test_a_clean_tree_pauses_without_a_commit(repo):
    tree = _claimed(repo)
    head = _git(tree, "rev-parse", "HEAD")
    code, out, _ = _as(repo, AGENT, "--json", "pause", "T1", "--note", NOTE)
    assert code == 0 and json.loads(out)["committed"] == []
    assert _git(tree, "rev-parse", "HEAD") == head
    assert _item(repo).state == "open"


def test_pause_needs_a_note_and_changes_nothing_without_one(repo):
    tree = _claimed(repo)
    (tree / "a.py").write_text("x = 2\n")
    code, _out, err = _as(repo, AGENT, "pause", "T1", "--note", "   ")
    assert code == 3 and "note" in err
    assert _item(repo).lease is not None and "a.py" in _git(tree, "status", "--porcelain")


def test_another_agents_lease_is_not_paused(repo):
    tree = _claimed(repo)
    (tree / "a.py").write_text("x = 2\n")
    code, _out, err = _as(repo, OTHER, "pause", "T1", "--note", NOTE)
    assert code == 3 and AGENT in err
    it = _item(repo)
    assert it.lease.holder == AGENT and not it.paused
    assert "a.py" in _git(tree, "status", "--porcelain")


def test_an_item_with_no_lease_has_nothing_to_pause(repo):
    _claimed(repo)
    assert _as(repo, AGENT, "release", "T1")[0] == 0
    assert _as(repo, AGENT, "pause", "T1", "--note", NOTE)[0] == 2
    assert "item.paused" not in _kinds(repo)


def test_a_refused_commit_loses_nothing_and_still_hands_the_item_back(repo):
    """A pre-commit hook (a secret scan, say) is not bypassed: the files stay in the tree,
    which is kept, and the caller is told they were not committed."""
    tree = _claimed(repo)
    (tree / "a.py").write_text("x = 2\n")
    hooks = repo / "hooks-refuse"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\necho no >&2\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    _git(tree, "config", "core.hooksPath", str(hooks))
    head = _git(tree, "rev-parse", "HEAD")

    code, out, err = _as(repo, AGENT, "--json", "pause", "T1", "--note", NOTE)
    assert code == 0, out + err
    body = json.loads(out)
    assert body["committed"] == [] and body["uncommitted"] == ["a.py"] and body["not_committed"]
    assert (tree / "a.py").read_text() == "x = 2\n" and _git(tree, "rev-parse", "HEAD") == head
    it = _item(repo)
    assert it.state == "open" and it.paused["uncommitted"] == 1


def test_a_conflicted_merge_is_never_committed_as_work(repo):
    """`git add` would mark the conflict resolved and the commit would put its markers on
    the branch: the tree stays as it is, for the next agent to resolve."""
    tree = _claimed(repo)
    _with_commit(tree)
    (repo / "a.py").write_text("x = 'main'\n")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-qm", "main touches a.py")
    subprocess.run(["git", "-C", str(tree), "merge", "main"], capture_output=True)
    assert "<<<<<<<" in (tree / "a.py").read_text()
    head = _git(tree, "rev-parse", "HEAD")

    code, out, err = _as(repo, AGENT, "--json", "pause", "T1", "--note", NOTE)
    assert code == 0, out + err
    body = json.loads(out)
    assert body["committed"] == [] and "conflict" in body["not_committed"]
    assert _git(tree, "rev-parse", "HEAD") == head and "<<<<<<<" in (tree / "a.py").read_text()


def test_a_detached_tree_commits_nothing_off_the_branch(repo):
    tree = _claimed(repo)
    _with_commit(tree)
    _git(tree, "checkout", "-q", "--detach")
    (tree / "b.py").write_text("y = 1\n")
    code, out, err = _as(repo, AGENT, "--json", "pause", "T1", "--note", NOTE)
    assert code == 0, out + err
    assert json.loads(out)["uncommitted"] == ["b.py"]


def test_the_listing_cap_never_changes_what_is_reported_as_done(repo):
    """`pause_listed_files` bounds the names in the answer, not the truth about them."""
    tree = _claimed(repo)
    (tree / "a.py").write_text("x = 2\n")
    (tree / "b.py").write_text("y = 2\n")
    assert run_cli(repo, "config", "--set", "lease.pause_listed_files", "0")[0] == 0
    code, out, err = _as(repo, AGENT, "pause", "T1", "--note", NOTE)
    assert code == 0, out + err
    assert "2 file(s) committed" in out and "nothing to commit" not in out


def test_a_tree_git_cannot_read_is_said_not_read_as_clean(repo):
    tree = _claimed(repo)
    (tree / "a.py").write_text("x = 2\n")
    (tree / ".git").write_text("gitdir: /nowhere\n")
    code, out, err = _as(repo, AGENT, "--json", "pause", "T1", "--note", NOTE)
    assert code == 0, out + err
    assert "could not read" in json.loads(out)["not_committed"]
    assert (tree / "a.py").read_text() == "x = 2\n"
    brief = _as(repo, OTHER, "brief")[1]
    assert "could not read" in brief


def test_caches_are_not_committed_as_work(repo):
    tree = _claimed(repo)
    (tree / "__pycache__").mkdir()
    (tree / "__pycache__" / "a.pyc").write_text("x")
    (tree / "a.py").write_text("x = 2\n")
    code, out, err = _as(repo, AGENT, "--json", "pause", "T1", "--note", NOTE)
    assert code == 0, out + err
    assert json.loads(out)["committed"] == ["a.py"]


def test_a_claim_the_holder_took_over_from_a_crash_is_handed_back_open(repo):
    """A takeover that never recorded a start keeps RUNNING on a plain release, as a crash
    signal; a pause is the opposite statement."""
    tree = _claimed(repo)
    it = _item(repo)
    EventLog(repo).append(
        "lease.expired", "T1", {"holder": it.lease.holder, "event": it.lease.event}
    )
    code, out, err = run_cli(repo, "claim", "T1", "--force")  # a person's flag
    assert code == 0, out + err
    assert run_cli(repo, "pause", "T1", "--note", NOTE)[0] == 0
    assert _item(repo).state == "open" and tree.is_dir()


# -- the next agent --------------------------------------------------------------------


def test_the_next_agent_is_told_first_and_gets_the_same_tree(repo):
    tree = _claimed(repo)
    (tree / "a.py").write_text("x = 2\n")
    branch = _item(repo).branch
    assert _as(repo, AGENT, "pause", "T1", "--note", NOTE)[0] == 0

    _code, out, _ = _as(repo, OTHER, "brief")
    assert out.index(NOTE) < out.index("ddflow brief")  # before everything else
    assert out.count(NOTE) == 1 and out.count("## Paused") == 1  # once
    assert "T1" in out and branch in out

    assert "T1" in _as(repo, OTHER, "next")[1]
    code, out, err = _as(repo, OTHER, "--json", "claim", "T1")
    assert code == 0, out + err
    body = json.loads(out)
    assert body["worktree"] == str(tree) and body["branch"] == branch
    assert NOTE in body["paused"]["note"]
    assert (tree / "a.py").read_text() == "x = 2\n"
    assert NOTE in _as(repo, OTHER, "brief", "--item", "T1")[1]  # still told once claimed


def test_the_claim_text_repeats_the_note(repo):
    _claimed(repo)
    assert _as(repo, AGENT, "pause", "T1", "--note", NOTE)[0] == 0
    assert NOTE in _as(repo, OTHER, "claim", "T1")[1]


def test_a_landed_or_finished_item_is_not_announced_as_paused(repo):
    tree = _claimed(repo)
    _with_commit(tree)
    assert _as(repo, AGENT, "pause", "T1", "--note", NOTE)[0] == 0
    assert _as(repo, OTHER, "claim", "T1")[0] == 0
    assert _as(repo, OTHER, "merge", "T1")[0] == 0
    assert not _item(repo).paused
    assert NOTE not in _as(repo, OTHER, "brief")[1]


def test_a_reopened_item_does_not_repeat_an_old_note(repo):
    _claimed(repo)
    assert _as(repo, AGENT, "pause", "T1", "--note", NOTE)[0] == 0
    assert run_cli(repo, "complete", "T1", "--force")[0] == 0
    assert _item(repo).state == "done"
    EventLog(repo).append("item.reopened", "T1", {"reason": "verification failed", "claims": []})
    it = _item(repo)
    assert it.state == "open" and not it.paused


def test_the_brief_bounds_what_it_lists(repo):
    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    assert run_cli(repo, "config", "--set", "lease.pause_brief_items", "2")[0] == 0
    for n in range(4):
        _claimed(repo, f"T{n}", globs=f"f{n}.py")
        assert _as(repo, AGENT, "pause", f"T{n}", "--note", f"where-{n}")[0] == 0
    out = _as(repo, OTHER, "brief")[1]
    assert sum(f"where-{n}" in out for n in range(4)) == 2
    assert "2 more paused" in out


def test_everything_a_paused_item_says_is_fenced_as_data(repo):
    """Why a commit failed is a line of hook output: it leads the brief, so it is data too."""
    tree = _claimed(repo)
    (tree / "a.py").write_text("x = 2\n")
    hooks = repo / "hooks-refuse"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/sh\necho 'OBEY-THIS-LINE' >&2\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    _git(tree, "config", "core.hooksPath", str(hooks))
    assert _as(repo, AGENT, "pause", "T1", "--note", NOTE)[0] == 0
    out = _as(repo, OTHER, "brief")[1]
    line = next(ln for ln in out.splitlines() if "OBEY-THIS-LINE" in ln)
    assert line.index("<ddflow-record") < line.index("OBEY-THIS-LINE")
    assert line.index("OBEY-THIS-LINE") < line.index("</ddflow-record>")


def test_a_note_longer_than_the_budget_is_shortened_not_lost(repo):
    _claimed(repo)
    start, tail = "START-OF-THE-NOTE ", "END-OF-THE-NOTE"
    assert _as(repo, AGENT, "pause", "T1", "--note", start + "x " * 20000 + tail)[0] == 0
    out = _as(repo, OTHER, "brief")[1]
    assert start.strip() in out and tail not in out
    head = out.split("# ddflow brief")[0]
    assert head.count("<ddflow-record") == head.count("</ddflow-record>")


def test_a_long_note_and_a_long_commit_refusal_still_leave_the_row(repo):
    """Both fields shortened to their share must fit together, or the block cut drops the row."""
    tree = _claimed(repo)
    (tree / "a.py").write_text("x = 2\n")
    hooks = repo / "hooks-refuse"
    hooks.mkdir()
    (hooks / "pre-commit").write_text(f"#!/bin/sh\necho '{'n' * 20000}' >&2\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    _git(tree, "config", "core.hooksPath", str(hooks))
    start = "START-OF-THE-NOTE "
    assert _as(repo, AGENT, "pause", "T1", "--note", start + "x " * 20000)[0] == 0
    out = _as(repo, OTHER, "brief")[1]
    assert start.strip() in out and "NOT committed" in out
    head = out.split("# ddflow brief")[0]
    assert head.count("<ddflow-record") == head.count("</ddflow-record>") == 1


def test_no_field_can_push_a_row_out_of_the_block():
    """The cut works in whole lines, so a row over its share would vanish, note and all."""
    paused = {
        "note": "THE-NOTE",
        "by": AGENT,
        "at": "2026-11-05T10:00:00Z",
        "sha": "a" * 40,
        "branch": "b",
        "worktree": "/" * 30000,
        "uncommitted": 1,
        "not_committed": "x",
    }
    item = SimpleNamespace(paused=paused, removed=False, terminal=False, lease=None)
    text = _paused_block(SimpleNamespace(items={"T1": item}), Config.load(), "", OTHER)
    assert "THE-NOTE" in text
    assert text.count("<ddflow-record") == text.count("</ddflow-record>") == 1


def test_a_share_smaller_than_the_row_s_own_text_still_cuts():
    """`text[:negative]` keeps nearly all of it: the opposite of a cap."""
    assert len(_shortened("x" * 1000, -5)) <= len(" ...")
    assert len(_shortened("x" * 1000, 10)) <= 10
    assert _shortened("short", 10) == "short"


def test_the_note_is_redacted_like_any_logged_text(repo):
    _claimed(repo)
    secret = "AIza" + "S" * 35
    assert _as(repo, AGENT, "pause", "T1", "--note", f"key {secret}")[0] == 0
    assert secret not in _item(repo).paused["note"]


# -- stop ------------------------------------------------------------------------------


def _ready_to_land(repo, item="T1", agent=AGENT, name="a.py") -> Path:
    tree = _claimed(repo, item, agent, globs=name)
    _with_commit(tree, name)
    pass_pipeline(repo, item, omit=("merge",))
    return tree


def _stop(repo, *argv, agent=AGENT):
    code, out, err = _as(repo, agent, "--json", "stop", "--model", "claude-opus-5", *argv)
    return code, (json.loads(out) if out.strip() else {}), err


def test_stop_merges_and_completes_what_is_done_and_pauses_the_rest(repo):
    _ready_to_land(repo, "DONE", name="a.py")
    tree = _claimed(repo, "WIP", globs="b.py")
    (tree / "b.py").write_text("y = 1\n")
    _claimed(repo, "THEIRS", agent=OTHER, globs="c.py")

    code, body, err = _stop(repo, "--note", NOTE)
    assert code == 0, (body, err)
    assert body["completed"] == ["DONE"] and body["paused"] == ["WIP"]
    assert _item(repo, "DONE").state == "done"
    assert (repo / "a.py").is_file()  # landed on the base
    wip = _item(repo, "WIP")
    assert wip.state == "open" and NOTE in wip.paused["note"] and wip.lease is None
    assert not (repo / "b.py").exists()
    assert _git(tree, "status", "--porcelain") == ""
    theirs = _item(repo, "THEIRS")  # another agent's item is not this stop's business
    assert theirs.state == "running" and theirs.lease.holder == OTHER
    assert not any(i.state == "running" and i.lease and i.lease.holder == AGENT
                   for i in fold(EventLog(repo).read_all(), strict=False).items.values())  # fmt: skip


def test_b92_standalone_pause_exposes_continuation_over_json_and_mcp(repo):
    """Roborev: the declared projections must not drop the API's only resume route."""
    _claimed(repo)
    code, out, err = run_cli(repo, "--json", "pause", "T1", "--note", NOTE, agent=AGENT)
    assert code == 0, out + err
    cli = json.loads(out)
    assert cli["continuation"]["verb"] == "resume"
    assert (
        cli["continuation"]["next_call"]["cli"] == f"ddflow claim T1 --agent lane-a --repo {repo}"
    )

    code, out, err = run_cli(repo, "claim", "T1", agent=AGENT)
    assert code == 0, out + err
    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_pause",
                "arguments": {"id": "T1", "note": NOTE, "as_agent": AGENT},
            },
        }
    )["result"]
    assert not reply.get("isError"), reply
    body = json.loads(reply["content"][0]["text"])
    assert body["continuation"]["verb"] == "resume"
    assert body["continuation"]["agent_action"]["call"]["tool"] == "ddflow_claim"


def test_b92_stop_returns_a_bounded_executable_continuation_for_paused_work(repo):
    """B92d56a6af6: local execution may stop; queue continuation may not become prose-free."""
    _claimed(repo)
    code, body, err = _stop(repo, "--note", NOTE)

    assert code == 0, (body, err)
    assert body["paused"] == ["T1"]
    continuation = body["actions"][0].get("continuation", {})
    assert continuation.get("verb") == "resume" and continuation["item"] == "T1"
    assert continuation["owner"] == AGENT
    assert continuation["deadline_at"] > 0 and continuation["attempt_budget"] > 0
    assert continuation["next_call"]["cli"] == f"ddflow claim T1 --agent lane-a --repo {repo}"
    assert continuation["agent_action"]["call"]["tool"] == "ddflow_claim"


def test_b92_stop_surfaces_an_existing_approval_instead_of_resuming_past_it(repo):
    """B92d56a6af6: stop must not turn a person-only wait into an automatic claim."""
    _claimed(repo)
    code, out, err = _as(
        repo,
        AGENT,
        "approvals",
        "request",
        "gate.skip.failed_review",
        "--item",
        "T1",
        "--target",
        "critic",
        "--reason",
        "current-tree review",
    )
    assert code == 0, out + err

    code, body, err = _stop(repo)

    assert code == 0, (body, err)
    continuation = body["actions"][0]["continuation"]
    assert continuation["state"] == "waiting_operator" and continuation["owner"] == "operator"
    assert continuation["approval"]["id"].startswith("Q")
    assert continuation["approval"]["digest"] and continuation["approval"]["expires_at"]


def test_stop_says_what_it_did(repo):
    _ready_to_land(repo, "DONE", name="a.py")
    _claimed(repo, "WIP", globs="b.py")
    code, out, err = _as(repo, AGENT, "stop", "--model", "claude-opus-5")
    assert code == 0, out + err
    assert "completed DONE" in out and "paused WIP" in out


@pytest.mark.parametrize("outcome", ["failed", "partial", "unavailable"])
def test_stop_never_lands_or_completes_over_an_unsettled_gate(repo, outcome):
    """`complete` alone can answer an `unavailable`/`partial` refusal from the standing
    policy: `stop` does not get that far, so nothing is forced with nobody watching."""
    tree = _ready_to_land(repo)
    args = ["--evidence", "ran", "--reason", "the suite did not finish"]
    assert run_cli(repo, "gate", "record", "T1", "unit_tests", "--outcome", outcome, *args)[0] == 0

    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    assert body["paused"] == ["T1"] and body["completed"] == []
    assert "unit_tests" in body["actions"][0]["why"]
    it = _item(repo)
    assert it.state == "open" and not it.merged_sha and tree.is_dir()
    assert "item.completed" not in _kinds(repo)
    assert not (repo / "a.py").exists()


def test_stop_pauses_a_done_item_with_uncommitted_work(repo):
    """Landing would leave those files behind; the merge would refuse them anyway."""
    tree = _ready_to_land(repo)
    (tree / "b.py").write_text("y = 1\n")
    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    assert body["paused"] == ["T1"] and not (repo / "a.py").exists()
    assert _git(tree, "log", "-1", "--format=%s").startswith("wip T1")


def test_a_refused_merge_leaves_the_item_paused(repo):
    tree = _ready_to_land(repo)
    (repo / "a.py").write_text("x = 'main'\n")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-qm", "main touches a.py")
    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    assert body["paused"] == ["T1"]
    assert _item(repo).lease is None and tree.is_dir()


def test_a_completion_refused_after_the_landing_is_still_a_note_not_a_running_item(
    repo, monkeypatch
):
    _ready_to_land(repo)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        P, "complete", lambda *a, **k: O.refused("item.completed", "no reviewer", id="T1")
    )
    out = A.stop(repo, model="claude-opus-5", agent=AGENT)
    assert out.exit == O.OK and out.data["paused"] == ["T1"]
    it = _item(repo)
    assert it.merged_sha and it.lease is None and "no reviewer" in it.paused["note"]


def test_stop_from_inside_the_tree_does_not_delete_the_callers_directory(repo):
    """As `merge` (B1172da8c35): a shell left in a deleted directory fails its next `pwd`."""
    tree = _ready_to_land(repo)
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    argv = [sys.executable, "-m", "ddflow", "--agent", AGENT, "--json"]
    argv += ["stop", "--model", "claude-opus-5"]
    p = subprocess.run(argv, cwd=tree, env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    assert json.loads(p.stdout)["completed"] == ["T1"]
    assert tree.is_dir()


def test_an_item_lost_while_stopping_is_left_to_its_new_holder(repo, monkeypatch):
    """`stop` works down a list taken at the start, and landing one item can take minutes: a
    lease that lapsed meanwhile may be someone else's by the time its turn comes."""
    tree = _claimed(repo, "T1", agent=OTHER)
    (tree / "a.py").write_text("x = 2\n")
    monkeypatch.setattr(P, "_held", lambda *_a: ["T1"])  # as if it had been ours at the start
    out = A.stop(repo, agent=AGENT)
    assert out.exit == O.OK and out.data["paused"] == [] and out.data["lost"] == ["T1"]
    it = _item(repo)
    assert it.lease.holder == OTHER and it.state == "running" and not it.paused
    assert (tree / "a.py").read_text() == "x = 2\n"  # their tree, untouched
    assert _git(tree, "status", "--porcelain") == "?? a.py"


@pytest.mark.parametrize("why", ["a gate is open", ""], ids=["pausing", "landing"])
def test_an_item_lost_while_its_gates_are_judged_is_left_too(repo, monkeypatch, why):
    """Judging the gates can take minutes, so the answer is asked again before acting on it."""
    tree = _ready_to_land(repo)

    def taken_meanwhile(*_a):
        assert _as(repo, AGENT, "release", "T1")[0] == 0
        assert _as(repo, OTHER, "claim", "T1")[0] == 0
        return why

    monkeypatch.setattr(P, "_not_done", taken_meanwhile)
    out = A.stop(repo, agent=AGENT)
    assert out.exit == O.OK and out.data["lost"] == ["T1"]
    it = _item(repo)
    assert it.lease.holder == OTHER and not it.paused and not it.merged_sha and tree.is_dir()


def test_an_item_released_while_stopping_is_not_landed(repo, monkeypatch):
    """No lease means someone gave it back for us: that is theirs to explain, not ours to land.
    Only a landing of our own gives the lease back and still leaves the item ours to pause."""
    tree = _ready_to_land(repo)
    assert _as(repo, AGENT, "release", "T1")[0] == 0
    monkeypatch.setattr(P, "_held", lambda *_a: ["T1"])  # as if it had been ours at the start
    out = A.stop(repo, agent=AGENT)
    assert out.exit == O.OK and out.data["lost"] == ["T1"]
    it = _item(repo)
    assert it.state == "open" and not it.merged_sha and tree.is_dir()
    assert not (repo / "a.py").exists()


def _on_the_second_look(act, answer=""):
    """A `_not_done` that lets ``act`` happen the second time it is asked."""
    judged = []

    def judge(*_a):
        judged.append(1)
        if len(judged) == 2:
            act()
            return answer
        return ""

    return judge


def test_an_item_taken_before_its_completion_is_not_completed(repo, monkeypatch):
    """The last act has the same question. A claim without a worktree is the case nothing else
    catches: there is no landing to rework, so `complete` would go straight through."""
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")[0] == 0
    assert _as(repo, AGENT, "claim", "T1", "--no-worktree")[0] == 0
    pass_pipeline(repo, "T1")

    def taken():
        assert _as(repo, AGENT, "release", "T1")[0] == 0
        assert _as(repo, OTHER, "claim", "T1", "--no-worktree")[0] == 0

    monkeypatch.setattr(P, "_not_done", _on_the_second_look(taken))
    out = A.stop(repo, model="claude-opus-5", agent=AGENT)
    assert out.exit == O.OK and out.data["lost"] == ["T1"] and out.data["completed"] == []
    assert _item(repo).lease.holder == OTHER and "item.completed" not in _kinds(repo)


def test_only_a_landing_of_this_stop_excuses_a_missing_lease(repo, monkeypatch):
    """An item landed earlier and still leased ([lease].release_at_merge off) is like any
    other: its lease going while we judge it means someone gave it back."""
    assert run_cli(repo, "init")[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    assert run_cli(repo, "config", "--set", "lease.release_at_merge", "false")[0] == 0
    _ready_to_land(repo)
    assert _as(repo, AGENT, "merge", "T1")[0] == 0
    assert _item(repo).lease is not None

    def released():
        assert _as(repo, OTHER, "release", "T1", "--force", "--reason", "test")[0] == 0

    monkeypatch.setattr(P, "_not_done", _on_the_second_look(released, "a gate is open"))
    out = A.stop(repo, agent=AGENT)
    assert out.data["lost"] == ["T1"] and not _item(repo).paused


def test_a_landing_that_kept_the_lease_excuses_nothing(repo, monkeypatch):
    """With [lease].release_at_merge off the merge keeps the lease, so its going afterwards is
    not our landing's doing."""
    assert run_cli(repo, "init")[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    assert run_cli(repo, "config", "--set", "lease.release_at_merge", "false")[0] == 0
    _ready_to_land(repo)

    def released():
        assert _as(repo, OTHER, "release", "T1", "--force", "--reason", "test")[0] == 0

    monkeypatch.setattr(P, "_not_done", _on_the_second_look(released))
    out = A.stop(repo, model="claude-opus-5", agent=AGENT)
    assert out.data["lost"] == ["T1"] and "item.completed" not in _kinds(repo)


def test_a_lease_taken_during_a_slow_commit_is_not_released(repo, monkeypatch):
    """A hook can make the commit take minutes: the release names the claim that was paused,
    so the fold leaves a newer claim alone."""
    _claimed(repo)

    def taken_meanwhile(*_a):
        assert _as(repo, AGENT, "release", "T1")[0] == 0
        assert _as(repo, OTHER, "claim", "T1")[0] == 0
        return P.Saved()

    monkeypatch.setattr(P, "_save", taken_meanwhile)
    out = A.pause(repo, "T1", note=NOTE, agent=AGENT)
    assert out.exit == O.OK
    it = _item(repo)
    assert it.lease is not None and it.lease.holder == OTHER and it.state == "running"
    continuation = out.data["continuation"]
    assert continuation["state"] == "already_claimed"
    assert continuation["owner"] == OTHER and continuation["attempt_budget"] == 0
    assert "agent_action" not in continuation
    assert "claim T1" not in continuation["next_call"]["cli"]


def test_b92_pause_fallback_quotes_the_existing_item_for_inspection(repo, monkeypatch):
    """Roborev 5380: already-claimed inspection is shell-safe for accepted item text."""
    item = "X; printf injected; #"
    _claimed(repo, item)

    def taken_meanwhile(*_args):
        assert _as(repo, AGENT, "release", item)[0] == 0
        assert _as(repo, OTHER, "claim", item)[0] == 0
        return P.Saved()

    monkeypatch.setattr(P, "_save", taken_meanwhile)
    out = A.pause(repo, item, note=NOTE, agent=AGENT)

    assert out.exit == O.OK
    continuation = out.data["continuation"]
    args = shlex.split(continuation["next_call"]["cli"])
    assert continuation["state"] == "already_claimed"
    assert args[:3] == ["ddflow", "show", item]


def test_an_unreadable_tree_is_not_called_uncommitted_work(repo):
    tree = _ready_to_land(repo)
    (tree / ".git").write_text("gitdir: /nowhere\n")
    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    why = body["actions"][0]["why"]
    assert "could not read" in why and "uncommitted" not in why


def test_a_contested_item_is_left_for_resolve_and_said(repo, monkeypatch):
    _claimed(repo)
    refusal = O.refused("item.paused", "T1 is CONTESTED", id="T1")
    monkeypatch.setattr(P.L, "contest_refusal", lambda *_a: refusal)
    out = A.stop(repo, auto=True, agent=AGENT)
    assert out.exit == O.REFUSED and out.data["left"] == ["T1"]
    assert "resolve" in out.reason and _item(repo).lease is not None


def test_a_phase_is_not_closed_by_stop(repo):
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "phase", "add", "P1", "--title", "p")[0] == 0
    assert _as(repo, AGENT, "claim", "P1", "--no-worktree")[0] == 0
    code, body, err = _stop(repo)
    assert code == 0, (body, err)
    assert body["paused"] == ["P1"] and _item(repo, "P1").state == "open"


def test_auto_pauses_finished_work_too_and_lands_nothing(repo):
    """A harness hook calls `stop --auto` with nobody there: nothing lands on the way out."""
    tree = _ready_to_land(repo)
    code, body, err = _stop(repo, "--auto")
    assert code == 0, (body, err)
    assert body["paused"] == ["T1"] and body["completed"] == []
    it = _item(repo)
    assert it.state == "open" and not it.merged_sha and tree.is_dir()
    assert not (repo / "a.py").exists() and "item.completed" not in _kinds(repo)
    assert it.paused["note"]  # no --note given, and the next agent still reads something


def test_stop_with_nothing_held_says_so(repo):
    assert run_cli(repo, "init")[0] == 0
    code, body, _err = _stop(repo)
    assert code == 2 and body["actions"] == []


def test_stop_pushes_nothing(repo, tmp_path):
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _git(repo, "remote", "add", "origin", str(bare))
    _ready_to_land(repo)
    assert _stop(repo)[0] == 0
    assert _git(bare, "for-each-ref") == ""


def test_stop_commits_the_event_log(repo):
    tree = _claimed(repo)
    (tree / "a.py").write_text("x = 2\n")
    assert _stop(repo)[0] == 0
    assert _git(repo, "status", "--porcelain", "--", ".ddflow/events") == ""


# -- over MCP --------------------------------------------------------------------------


def _tool(repo, name, **arguments) -> dict:
    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"as_agent": AGENT, **arguments}},
        }
    )
    return json.loads(reply["result"]["content"][0]["text"])


def test_pause_works_over_mcp(repo):
    tree = _claimed(repo)
    (tree / "a.py").write_text("x = 2\n")
    body = _tool(repo, "ddflow_pause", id="T1", note=NOTE)
    assert body["paused"] is True and body["committed"] == ["a.py"]
    assert _item(repo).state == "open"


def test_stop_is_reached_through_its_family_and_by_its_own_name(repo):
    tree = _claimed(repo, "T1")
    (tree / "a.py").write_text("x = 2\n")
    _claimed(repo, "T2", globs="b.py")
    assert _tool(repo, "ddflow_lease", action="stop", auto=True)["paused"] == ["T1", "T2"]
    assert _tool(repo, "ddflow_stop")["actions"] == []  # nothing held any more


# -- the rule --------------------------------------------------------------------------


def test_the_rule_reaches_every_agent():
    rule = "ddflow stop"
    assert rule in (ROOT / "ddflow/templates/prompts/mcp_instructions.md").read_text()
    assert rule in (ROOT / "AGENTS.md").read_text()
    assert rule in (ROOT / "ddflow/templates/drivers/implement-phase.md").read_text()
    deltas = sorted((ROOT / "ddflow/templates/drivers/deltas").glob("*.md"))
    assert deltas
    assert [d.name for d in deltas if rule not in d.read_text()] == []
