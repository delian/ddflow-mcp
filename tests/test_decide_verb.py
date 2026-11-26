"""Decide tasks ignore inherited phase gates, and `ddflow decide` closes one from its
record: writes the document, lands it, completes (DX-decide-claim)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api.decide import _append_block, render
from ddflow.core.autoorder import is_decide
from ddflow.core.model import fold
from ddflow.core.schedule import inherited_deps
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP


def _git(where: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(where), *args], check=True, capture_output=True, text=True
    ).stdout


def _state(repo):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    return repo


def _queue(repo, tags: str):
    run_cli(repo, "phase", "add", "P-gate", "--title", "gate")
    run_cli(repo, "task", "add", "G1", "--title", "g", "--globs", "src/g.py")
    run_cli(
        repo,
        "phase",
        "add",
        "P-next",
        "--title",
        "next",
        "--needs",
        "P-gate",
        "--needs-apply",
        "tasks",
    )
    code, _o, err = run_cli(
        repo, "task", "add", "X-decide", "--title", "x", "--phase", "P-next",
        "--globs", "docs/ddflow/decisions/x.md", "--tags", tags,
    )  # fmt: skip
    assert code == 0, err


def test_a_decide_task_does_not_inherit_its_phases_needs(proj):
    _queue(proj, "decide")
    st = _state(proj)
    assert inherited_deps(st, st.items["X-decide"]) == []


def test_other_tasks_still_inherit_them(proj):
    _queue(proj, "docs")
    run_cli(
        proj,
        "task",
        "add",
        "X-code",
        "--title",
        "X-code fixture",
        "--phase",
        "P-next",
        "--globs",
        "core/x.py",
    )
    st = _state(proj)
    assert ("P-next", "P-gate") in inherited_deps(st, st.items["X-code"])


def test_decide_writes_lands_and_completes(proj):
    _queue(proj, "decide")
    run_cli(
        proj, "decision", "add", "--id", "D-x-r2", "--title", "Pick x",
        "--decision", "Use x.", "--context", "Why.", "--new",
    )  # fmt: skip
    assert run_cli(proj, "chore", "approve")[0] == 0
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    code, out, err = run_cli(
        proj, "--json", "decide", "X-decide", "--decision-id", "D-x-r2", "--model", "claude"
    )
    assert code == 0, err
    assert json.loads(out)["path"] == "docs/ddflow/decisions/x.md"
    assert _state(proj).items["X-decide"].state == "done"
    doc = _git(proj, "show", "HEAD:docs/ddflow/decisions/x.md")
    assert "## D-x-r2: Pick x" in doc and "**Decision.** Use x." in doc


def test_decide_removes_the_worktree_and_branch_like_merge(proj):
    """B4d6683d61c: decide landed and completed but left .ddflow/worktrees/<task> and its branch,
    while `ddflow merge` removes them unless --keep."""
    _queue(proj, "decide")
    run_cli(
        proj, "decision", "add", "--id", "D-x-r2", "--title", "Pick x",
        "--decision", "Use x.", "--context", "Why.", "--new",
    )  # fmt: skip
    assert run_cli(proj, "chore", "approve")[0] == 0
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    it = _state(proj).items["X-decide"]
    wt, branch = proj / it.worktree, it.branch  # recorded relative to the repo
    assert wt.exists() and branch
    code, out, err = run_cli(
        proj, "decide", "X-decide", "--decision-id", "D-x-r2", "--model", "claude"
    )
    assert code == 0, err
    assert "worktree removed" in out, out  # roborev 5334/5337: said, never claiming the branch
    assert not wt.exists(), f"worktree left behind: {wt}"
    assert branch not in _git(proj, "branch", "--list", branch), f"branch left behind: {branch}"


def test_decide_from_inside_the_tree_says_it_kept_it_and_why(proj):
    """B4d6683d61c: run from inside the task's worktree (where a claim sends an agent), merge and
    complete rightly keep the tree (B1172da8c35), but decide dropped their reason, so the tree
    was left with no word; decide must report worktree_removed and the kept reason."""
    from ddflow.api.decide import decide

    _queue(proj, "decide")
    run_cli(
        proj, "decision", "add", "--id", "D-x-r2", "--title", "Pick x",
        "--decision", "Use x.", "--context", "Why.", "--new",
    )  # fmt: skip
    assert run_cli(proj, "chore", "approve")[0] == 0
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    wt = proj / _state(proj).items["X-decide"].worktree
    out = decide(proj, "X-decide", decision_id="D-x-r2", model="claude", called_from=wt)
    assert out.ok, out.reason
    assert out.data["worktree_removed"] is False, out.data
    assert "standing in it" in out.data["kept_reason"], out.data
    assert "ddflow cleanup" in out.data["text"], out.data["text"]


def test_decide_refuses_an_unrecorded_decision(proj):
    _queue(proj, "decide")
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    code, _out, err = run_cli(proj, "decide", "X-decide", "--decision-id", "D-none")
    assert code != 0 and "D-none" in err
    assert _state(proj).items["X-decide"].state != "done"


def test_decide_refuses_a_task_that_is_not_a_decide_task(proj):
    _queue(proj, "docs")
    code, _out, err = run_cli(proj, "decide", "X-decide", "--decision-id", "D-none")
    assert code == 3 and "not a decide task" in err


def test_decide_tag_is_matched_ignoring_case_and_padding(proj):
    _queue(proj, "Decide")
    st = _state(proj)
    assert inherited_deps(st, st.items["X-decide"]) == []


def test_an_unapproved_chore_list_commits_nothing(proj):
    _queue(proj, "decide")
    run_cli(proj, "decision", "add", "--id", "D-x", "--title", "t", "--decision", "d", "--new")
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    code, _out, err = run_cli(proj, "decide", "X-decide", "--decision-id", "D-x")
    assert code == 3 and "chore approve" in err
    wt = Path(_state(proj).items["X-decide"].worktree)
    wt = wt if wt.is_absolute() else (proj / wt).resolve()
    assert not (wt / "docs/ddflow/decisions/x.md").exists()


def test_is_decide_strips_padding_and_case():
    assert is_decide(["task", "decide "]) and is_decide([" Decision"]) and not is_decide(["docs"])


def test_decide_outside_the_chore_globs_is_refused(proj):
    _queue(proj, "decide")
    run_cli(proj, "decision", "add", "--id", "D-x", "--title", "t", "--decision", "d", "--new")
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    run_cli(proj, "update", "X-decide", "--globs", "notes/x.md")
    code, _out, err = run_cli(
        proj, "decide", "X-decide", "--decision-id", "D-x", "--path", "notes/x.md"
    )
    assert code == 3 and "[chore].globs" in err


def test_decide_prints_what_landed(proj):
    _queue(proj, "decide")
    run_cli(proj, "decision", "add", "--id", "D-x", "--title", "t", "--decision", "d", "--new")
    assert run_cli(proj, "chore", "approve")[0] == 0
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    code, out, err = run_cli(proj, "decide", "X-decide", "--decision-id", "D-x")
    assert code == 0, err
    assert "X-decide decided by D-x" in out


def _queue_doc(repo, glob: str, tags: str = "decide"):
    run_cli(repo, "phase", "add", "P-gate", "--title", "gate")
    run_cli(repo, "task", "add", "G1", "--title", "g", "--globs", "src/g.py")
    run_cli(
        repo,
        "phase",
        "add",
        "P-next",
        "--title",
        "next",
        "--needs",
        "P-gate",
        "--needs-apply",
        "tasks",
    )
    code, _o, err = run_cli(
        repo, "task", "add", "X-decide", "--title", "x", "--phase", "P-next",
        "--globs", glob, "--tags", tags,
    )  # fmt: skip
    assert code == 0, err


def test_decide_defaults_to_a_doc_the_task_globs_name(proj):
    # The slug `D-x` is `x`, but the task already globs `answers.md`: the default path must
    # be the task's own doc, not a `<slug>.md` the globs do not cover (B502b06b881).
    _queue_doc(proj, "docs/ddflow/decisions/answers.md")
    run_cli(proj, "decision", "add", "--id", "D-x", "--title", "t", "--decision", "d", "--new")
    assert run_cli(proj, "chore", "approve")[0] == 0
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    code, out, err = run_cli(proj, "--json", "decide", "X-decide", "--decision-id", "D-x")
    assert code == 0, err
    assert json.loads(out)["path"] == "docs/ddflow/decisions/answers.md"


def test_decide_keeps_an_existing_doc_and_appends_the_body(proj):
    _queue_doc(proj, "docs/ddflow/decisions/x.md")
    run_cli(proj, "decision", "add", "--id", "D-x", "--title", "t", "--decision", "d", "--new")
    assert run_cli(proj, "chore", "approve")[0] == 0
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    wt = Path(_state(proj).items["X-decide"].worktree)
    wt = wt if wt.is_absolute() else (proj / wt).resolve()
    doc = wt / "docs/ddflow/decisions/x.md"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("# Proposal\n\nAlready drafted before the decision landed.\n")
    code, _out, err = run_cli(
        proj, "--json", "decide", "X-decide", "--decision-id", "D-x",
        "--append", "--body", "Q: left open?\nA: settled now.",
    )  # fmt: skip
    assert code == 0, err
    assert _state(proj).items["X-decide"].state == "done"
    landed = _git(proj, "show", "HEAD:docs/ddflow/decisions/x.md")
    assert "Already drafted before the decision landed." in landed
    assert "**Decision.** d" in landed  # the restated record still lands with the body
    assert "Q: left open?" in landed and "A: settled now." in landed


def test_decide_appending_is_idempotent_on_a_retry():
    restatement = "## D-x: t\n\n**Decision.** d"
    block = restatement + "\n\nQ: left open?\nA: settled now.\n"
    # A refused commit re-run with the same block: the block is not written below itself.
    assert _append_block(block, block).rstrip("\n") == block.rstrip("\n")
    # The same retry never deletes a document already on disk, only extends it.
    proposal = "# Proposal\n\nAlready drafted.\n"
    assert _append_block(proposal, block).rstrip("\n") == proposal.rstrip(
        "\n"
    ) + "\n\n" + block.rstrip("\n")


def test_a_retried_append_lands_the_restatement_once(proj):
    # A first `--append --body` wrote the restatement and Q-and-A, then its commit was
    # refused, leaving the file behind; the retry must not write either a second time.
    _queue_doc(proj, "docs/ddflow/decisions/x.md")
    run_cli(proj, "decision", "add", "--id", "D-x", "--title", "t", "--decision", "d", "--new")
    assert run_cli(proj, "chore", "approve")[0] == 0
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    st = _state(proj)
    wt = Path(st.items["X-decide"].worktree)
    wt = wt if wt.is_absolute() else (proj / wt).resolve()
    doc = wt / "docs/ddflow/decisions/x.md"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text(
        render("X-decide", st.decisions["D-x"]).rstrip("\n")
        + "\n\nQ: left open?\nA: settled now.\n"
    )
    code, _out, err = run_cli(
        proj, "--json", "decide", "X-decide", "--decision-id", "D-x",
        "--append", "--body", "Q: left open?\nA: settled now.",
    )  # fmt: skip
    assert code == 0, err
    landed = _git(proj, "show", "HEAD:docs/ddflow/decisions/x.md")
    assert landed.count("Q: left open?") == 1 and landed.count("## D-x: t") == 1


def test_decide_a_pattern_glob_still_lands_at_the_slug(proj):
    _queue_doc(proj, "docs/ddflow/decisions/*.md")
    run_cli(proj, "decision", "add", "--id", "D-x", "--title", "t", "--decision", "d", "--new")
    assert run_cli(proj, "chore", "approve")[0] == 0
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    code, out, err = run_cli(proj, "--json", "decide", "X-decide", "--decision-id", "D-x")
    assert code == 0, err
    assert json.loads(out)["path"] == "docs/ddflow/decisions/x.md"


def test_an_incidental_literal_does_not_shadow_the_slug_a_pattern_covers(proj):
    # A README index glob + a *.md pattern: the slug path matches the pattern, so it wins
    # over the incidental literal (a decision must not land in README.md).
    _queue_doc(proj, "docs/ddflow/decisions/README.md,docs/ddflow/decisions/*.md")
    run_cli(proj, "decision", "add", "--id", "D-x", "--title", "t", "--decision", "d", "--new")
    assert run_cli(proj, "chore", "approve")[0] == 0
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    code, out, err = run_cli(proj, "--json", "decide", "X-decide", "--decision-id", "D-x")
    assert code == 0, err
    assert json.loads(out)["path"] == "docs/ddflow/decisions/x.md"


def test_decide_body_lands_on_a_fresh_doc(proj):
    _queue_doc(proj, "docs/ddflow/decisions/x.md")
    run_cli(proj, "decision", "add", "--id", "D-x", "--title", "t", "--decision", "d", "--new")
    assert run_cli(proj, "chore", "approve")[0] == 0
    assert run_cli(proj, "claim", "X-decide")[0] == 0
    code, _out, err = run_cli(
        proj, "--json", "decide", "X-decide", "--decision-id", "D-x",
        "--body", "The person's own words.",
    )  # fmt: skip
    assert code == 0, err
    landed = _git(proj, "show", "HEAD:docs/ddflow/decisions/x.md")
    assert "The person's own words." in landed


def test_a_back_merge_warning_survives_a_removed_tree():
    """roborev 5322: merge removed the tree but its back-merge failed; decide must not blank it."""
    from ddflow.api.decide import _tree_outcome

    removed, kept = _tree_outcome(
        {"worktree_removed": True, "kept_reason": "back-merge FAILED into develop"}, {}
    )
    assert removed is True and "back-merge FAILED" in kept
    assert _tree_outcome({"worktree_removed": True, "kept_reason": ""}, {}) == (True, "")
    same = "worktree kept: you are standing in it"
    assert _tree_outcome({"kept_reason": same}, {"kept_reason": same}) == (False, same)
