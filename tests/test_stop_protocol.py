"""The stop protocol: an agent leaves with its work saved and no item RUNNING (B-hy-stop-protocol)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from conftest import run_cli
from helpers import requires_no_check

from ddflow.api.lifecycle.brief import _paused_block, _shortened
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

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
        requires_no_check(repo)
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
    requires_no_check(repo)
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
