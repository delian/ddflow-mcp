"""`recover` offers `complete` for an item already merged to main (Ba2eff5726b).

An item whose merge gate passed and whose commit is on the base, with its lease expired and
its worktree gone, was reported as "worktree is gone; nothing to salvage. `ddflow release`".
Release only puts it back in the queue to be claimed and merged AGAIN; the one thing left to
do is finish it, and nothing said so. `scan` now names the completion, and what it still
wants.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import pass_pipeline, run_cli

from ddflow.api import lifecycle as LC
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import leases as L

_DOC_GATES = (
    "implement",
    "research",
    "rules",
    "rubber_duck",
    "critic",
    "standards",
    "bug_hunt",
    "dedupe",
)


def _git(*a: str) -> None:
    subprocess.run(["git", *a], check=True, capture_output=True)


def _merged(
    repo: Path,
    item: str,
    rel: str,
    globs: list[str] | None = None,
    keep: bool = False,
    gates: bool = False,
) -> None:
    """``item`` claimed, one file committed on its branch, merged by ddflow."""
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    log.append("task.added", item, {"parent": "P1", "title": item, "globs": globs or [rel]})
    out = LC.claim(repo, item, agent="worker")
    assert out.exit == 0, out.reason
    wt = Path(out.data["worktree"])
    (wt / rel).parent.mkdir(parents=True, exist_ok=True)
    (wt / rel).write_text("x = 1\n")
    _git("-C", str(wt), "add", "-A")
    ident = ["-c", "user.email=t@e.com", "-c", "user.name=T"]
    _git("-C", str(wt), *ident, "commit", "-qm", f"{item} work")
    if gates:  # outcomes recorded while the work is still in its tree, as the pipeline wants
        for g in _DOC_GATES:
            run_cli(repo, "gate", "record", item, g, "--outcome", "passed", "--evidence", f"{g} ok")
    # These tests are about a lapsed lease on a merged item, which the merge itself no longer
    # leaves behind unless [lease].release_at_merge is off (LK-release-at-merge).
    run_cli(repo, "config", "--set", "lease.release_at_merge", "false")
    assert LC.merge(repo, item, agent="worker", keep=keep).exit == 0
    EventLog(repo, "worker").append(
        "session.started", "s1", {"agent": "worker", "model": "claude-opus-5"}
    )


def _recs(repo: Path, item: str, *, later: float = 10_000.0) -> list[L.Recovery]:
    """The scan from ``later`` seconds on: the lease has lapsed."""
    return [
        r
        for r in L.scan(EventLog(repo, "scanner"), Config.load(repo), repo, now=time.time() + later)
        if r.item == item
    ]


def test_a_merged_item_with_a_lapsed_lease_is_advised_to_complete(repo):
    _merged(repo, "T1", "src/T1/a.py")
    (rec,) = _recs(repo, "T1")
    assert rec.kind == "expired_lease"
    assert "ddflow complete T1" in rec.advice, rec.advice
    assert "merged" in rec.advice
    assert "ddflow release" not in rec.advice, rec.advice


def test_the_advice_names_what_complete_still_wants(repo):
    _merged(repo, "T1", "src/T1/a.py")
    (rec,) = _recs(repo, "T1")
    assert "required gate(s) not passed" in rec.advice and "unit_tests" in rec.advice, rec.advice
    assert "then `ddflow complete T1 --model <author model>`" in rec.advice, rec.advice


def test_the_advised_path_works(repo):
    """Another agent records the outcomes against the lapsed lease and completes."""
    _merged(repo, "T1", "src/T1/a.py")
    pass_pipeline(repo, "T1", omit=("merge",))
    assert L.expire(EventLog(repo, "scanner"), "T1", reason="lapsed"), "the lease is lapsed"
    out = LC.complete(repo, "T1", agent="rescuer", model="claude-opus-5")
    assert out.exit == 0, out.reason


def test_a_fully_recorded_item_is_told_to_complete_outright(repo):
    _merged(repo, "T1", "src/T1/a.py")
    pass_pipeline(repo, "T1", omit=("merge",))
    (rec,) = _recs(repo, "T1")
    assert "Finish it: `ddflow complete T1 --model <author model>`" in rec.advice, rec.advice


def test_a_docs_only_item_is_not_owed_the_code_gates(repo):
    """The diff, not the declared globs, decides: the item declares code AND docs, but what
    landed is a document, so it runs the doc pipeline and is not owed unit_tests."""
    _merged(repo, "T1", "docs/note.md", globs=["src/T1/*", "docs/*"])
    for g in (
        "implement",
        "research",
        "rules",
        "rubber_duck",
        "critic",
        "standards",
        "bug_hunt",
        "dedupe",
    ):
        run_cli(repo, "gate", "record", "T1", g, "--outcome", "passed", "--evidence", f"{g} ok")
    run_cli(repo, "gate", "skip", "T1", "unit_tests", "--reason", "docs-only change, no code")
    out = LC.complete(repo, "T1", agent="rescuer", model="claude-opus-5")
    assert out.exit == 0, out.reason


def test_an_unmerged_item_is_still_only_advised_to_release(repo):
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    log.append("task.added", "T2", {"parent": "P1", "title": "T2", "globs": ["src/T2/*"]})
    out = LC.claim(repo, "T2", agent="worker")
    _git("-C", str(repo), "worktree", "remove", "--force", out.data["worktree"])
    (rec,) = _recs(repo, "T2")
    assert rec.salvageable is False, rec.advice
    assert "complete" not in rec.advice and "ddflow release T2" in rec.advice, rec.advice


def test_a_kept_clean_tree_with_no_lease_is_advised_to_complete_without_a_lease_clause(repo):
    """The orphan path, a docs-only item (no author model needed, so `complete` is open to
    it): merged with `keep`, lease released, the clean tree still there."""
    _merged(repo, "T1", "docs/note.md", globs=["docs/*"], keep=True, gates=True)
    assert L.release(EventLog(repo, "scanner"), "T1", note="released")
    (rec,) = _recs(repo, "T1")
    assert rec.kind == "orphan_worktree"
    assert "Finish it: `ddflow complete T1 --model <author model>`." in rec.advice, rec.advice
    assert "ddflow release" not in rec.advice and "lease" not in rec.advice


def test_a_finished_item_with_a_surviving_clean_tree_is_not_advised_to_complete_again(repo):
    _merged(repo, "T1", "src/T1/a.py", keep=True)
    log = EventLog(repo, "worker")
    L.release(log, "T1", note="released")
    sha = L._fold(log).items["T1"].merged_sha
    log.append("item.completed", "T1", {"sha": sha})
    assert not [r for r in _recs(repo, "T1") if "ddflow complete" in r.advice]


def test_a_done_item_with_a_lapsed_lease_reads_done_not_expired_lease(repo):
    """A DONE item whose lease lapsed but was never cleared reads DONE, not
    [expired_lease] (Ba73b94a6ad).

    `complete` keeps the expired lease record (it is owed nothing, but nothing clears
    it), and `release --note salvaged` on it is a no-op ('no lease'), so the
    expired-lease label is stale relative to the item's actual DONE state.
    """
    _merged(repo, "T1", "src/T1/a.py")
    log = EventLog(repo, "worker")
    assert L.expire(log, "T1", reason="lapsed"), "the lease lapsed on the record"
    sha = L._fold(log).items["T1"].merged_sha
    log.append("item.completed", "T1", {"sha": sha})
    assert not [r for r in _recs(repo, "T1") if r.kind == "expired_lease"]


def test_an_abandoned_item_with_a_lapsed_lease_is_still_recoverable(repo):
    """Ba73b94a6ad narrows the skip to DONE: an ABANDONED item is not "done", its
    branch may still hold work worth salvaging, so its lapsed lease stays reportable."""
    _merged(repo, "T1", "src/T1/a.py")
    log = EventLog(repo, "worker")
    assert L.expire(log, "T1", reason="lapsed"), "the lease lapsed on the record"
    log.append("item.abandoned", "T1", {"reason": "superseded"})
    assert [r for r in _recs(repo, "T1") if r.kind == "expired_lease"]


def test_the_advice_counts_the_blockers_it_does_not_list(repo, monkeypatch):
    _merged(repo, "T1", "src/T1/a.py")
    monkeypatch.setattr(L, "_SHOWN_BLOCKERS", 1)
    (rec,) = _recs(repo, "T1")
    assert " (+2 more)" in rec.advice, rec.advice


def test_a_gone_worktree_whose_branch_holds_unmerged_commits_is_salvageable(repo):
    """B5b1c6272c1: a removed tree proves nothing about the branch that carried it.

    An agent (or a merge) removed the worktree while the branch ``ddflow/T3`` still held
    commits main lacks. ``scan`` reported "worktree is gone; nothing to salvage" and told
    the operator to sweep it, throwing those commits away. It must count the branch's
    commits ahead of the base and report them as salvageable instead.
    """
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    log.append("task.added", "T3", {"parent": "P1", "title": "T3", "globs": ["src/T3/*"]})
    out = LC.claim(repo, "T3", agent="worker")
    wt = Path(out.data["worktree"])
    (wt / "src").mkdir(parents=True, exist_ok=True)
    (wt / "src" / "a.py").write_text("x = 1\n")
    _git("-C", str(wt), "add", "-A")
    ident = ["-c", "user.email=t@e.com", "-c", "user.name=T"]
    _git("-C", str(wt), *ident, "commit", "-qm", "T3 work")
    _git("-C", str(repo), "worktree", "remove", "--force", str(wt))
    (rec,) = _recs(repo, "T3")
    assert rec.salvageable is True, rec.advice
    assert rec.unmerged_commits >= 1, rec.advice
    assert "ddflow/T3" in rec.advice, rec.advice
    assert "resume it" in rec.advice and "recover --apply" in rec.advice, rec.advice


def test_a_gone_worktree_whose_branch_could_not_be_measured_is_not_called_empty(repo, monkeypatch):
    """The ``-1`` answer (no branch recorded, or git could not count) must not read as
    "nothing to salvage": unknown is never empty, and ``sweep`` acts on that verdict."""
    from ddflow.services.leases import recovery as REC

    monkeypatch.setattr(REC, "_branch_ahead", lambda repo, facts, cfg, branch: -1)
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    log.append("task.added", "T4", {"parent": "P1", "title": "T4", "globs": ["src/T4/*"]})
    out = LC.claim(repo, "T4", agent="worker")
    _git("-C", str(repo), "worktree", "remove", "--force", out.data["worktree"])
    (rec,) = _recs(repo, "T4")
    assert rec.salvageable is None, rec.advice
    assert "could not be measured" in rec.advice and "ddflow release T4" in rec.advice, rec.advice


def test_a_fatal_git_probe_leaves_the_branch_unmeasured(repo, monkeypatch):
    """A git that runs but fails fatally (exit 128) is "unknown" (-1), not a missing ref
    (0): folding it to 0 would reintroduce B5b1c6272c1. Exercises the real probe."""
    from ddflow.adapters import git as GG
    from ddflow.services.leases import recovery as REC

    monkeypatch.setattr(
        REC.G,
        "run",
        lambda repo, *a, **k: GG.GitResult(128, "", "fatal: not a git repository"),
    )
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    log.append("task.added", "T6", {"parent": "P1", "title": "T6", "globs": ["src/T6/*"]})
    out = LC.claim(repo, "T6", agent="worker")
    _git("-C", str(repo), "worktree", "remove", "--force", out.data["worktree"])
    (rec,) = _recs(repo, "T6")
    assert rec.salvageable is None, rec.advice
    assert "could not be measured" in rec.advice, rec.advice


def test_a_gone_worktree_with_no_branch_left_is_still_nothing_to_salvage(repo):
    """The branch was deleted along with the tree: genuinely nothing left, still nil, but
    NOT an "unknown" that the sweep would keep (the empty-vs-unknown distinction)."""
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    log.append("task.added", "T5", {"parent": "P1", "title": "T5", "globs": ["src/T5/*"]})
    out = LC.claim(repo, "T5", agent="worker")
    _git("-C", str(repo), "worktree", "remove", "--force", out.data["worktree"])
    _git("-C", str(repo), "branch", "-D", "ddflow/T5")
    (rec,) = _recs(repo, "T5")
    assert rec.salvageable is False, rec.advice
    assert "ddflow release T5" in rec.advice, rec.advice
