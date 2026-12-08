"""Pull-request mode after the adversarial review of its first version (split from `test_flow`).

The PR loop runs end to end against `tests/fakeforge.py`; the repository fixtures and the
work helpers are `test_flow`'s own.
"""

# ruff: noqa: F811 -- the fixtures are imported, then named as parameters
from __future__ import annotations

import json
import subprocess

from conftest import pass_pipeline, run_cli
from helpers import git as _git
from helpers import state_as_reader as _state
from test_flow import AUTHOR, _commit, _work, gitflow_pr, pr_repo  # noqa: F401 -- fixtures

from ddflow.core.model import REVIEW, Item
from ddflow.infra import forge as FG
from ddflow.services.flow import SyncReport, _report_queue

# -- the adversarial review of the first version (2026-09-27) ---------------------------


def test_an_item_in_review_cannot_be_claimed_without_force(pr_repo):
    """Claiming it let a push ride into a request its reviewers had already judged."""
    repo, _forge, _ = pr_repo
    _work(repo, "T1", "a.py", "a\n")
    run_cli(repo, "merge", "T1", "--model", AUTHOR)
    code, _out, err = run_cli(repo, "claim", "T1")
    assert code == 3 and "in review" in err
    assert _state(repo).items["T1"].state == REVIEW


def test_an_approval_of_an_older_head_does_not_merge_a_newer_push(pr_repo):
    """GitHub does not dismiss stale approvals by default. Merging on one pinned
    `--match-head-commit` to the head ddflow saw -- not the head that was approved."""
    repo, forge, _remote = pr_repo
    tree = _work(repo, "T1", "a.py", "a\n")
    run_cli(repo, "merge", "T1", "--model", AUTHOR)
    forge.approve(1)
    _commit(tree, "evil.py", "x\n", "feat: unreviewed")
    _git(tree, "push", "-q", "origin", "ddflow/T1")
    run_cli(repo, "pr", "sync")
    assert not forge.calls("pr", "merge"), "merged a head nobody approved"
    assert _state(repo).items["T1"].state == REVIEW
    forge.approve(1)  # the reviewer looks again, at the new head
    run_cli(repo, "pr", "sync")
    assert forge.calls("pr", "merge")
    assert _state(repo).items["T1"].state == "done"


def test_an_answered_change_request_does_not_bounce_the_item_again(pr_repo):
    """The forge keeps saying CHANGES_REQUESTED until the reviewer re-reviews, so after
    the fix was pushed every sync sent the item back with the same, answered, feedback."""
    repo, forge, _ = pr_repo
    tree = _work(repo, "T1", "a.py", "a\n")
    run_cli(repo, "merge", "T1", "--model", AUTHOR)
    forge.request_changes(1, "rename it")
    run_cli(repo, "pr", "sync")
    run_cli(repo, "claim", "T1")
    _commit(tree, "a.py", "renamed\n", "fix: review")
    pass_pipeline(repo, "T1", omit=("merge",))  # the fix is a new head: the gates run on it again
    run_cli(repo, "merge", "T1", "--model", AUTHOR)
    for _ in range(2):
        run_cli(repo, "pr", "sync")
    it = _state(repo).items["T1"]
    assert it.state == REVIEW and it.pr.rounds == 1, (it.state, it.pr.rounds)
    forge.request_changes(1, "still wrong")  # a NEW request, on the new head
    run_cli(repo, "pr", "sync")
    it = _state(repo).items["T1"]
    assert it.state == "open" and it.pr.rounds == 2


def test_decisions_are_seen_without_a_required_review_rule(pr_repo):
    """`reviewDecision` is null when no rule requires review; the reviews still exist."""
    repo, forge, _ = pr_repo
    _work(repo, "T1", "a.py", "a\n")
    run_cli(repo, "merge", "T1", "--model", AUTHOR)
    forge.request_changes(1, "no", decision=False)
    run_cli(repo, "pr", "sync")
    assert _state(repo).items["T1"].state == "open"


def test_a_stacked_request_merged_into_its_dependency_is_not_done_until_it_lands(pr_repo):
    repo, forge, _remote = pr_repo
    _work(repo, "T1", "a.py", "a\n")
    run_cli(repo, "merge", "T1", "--model", AUTHOR)
    run_cli(repo, "task", "add", "T2", "--title", "T2 fixture", "--globs", "b.py", "--needs", "T1")
    _work(repo, "T2", "b.py", "b\n")
    run_cli(repo, "merge", "T2", "--model", AUTHOR)
    forge.merge_as_human(2)  # into ddflow/T1, by a person
    run_cli(repo, "pr", "sync")
    assert _state(repo).items["T2"].state == REVIEW, "done while main lacks its code"
    forge.edit(1, state="CLOSED")
    run_cli(repo, "pr", "sync")
    t2 = _state(repo).items["T2"]
    assert t2.state == "blocked" and "not on main" in t2.blocked_reason, t2.blocked_reason


def test_a_stacked_request_merged_into_its_dependency_lands_with_it(pr_repo):
    repo, forge, _ = pr_repo
    _work(repo, "T1", "a.py", "a\n")
    run_cli(repo, "merge", "T1", "--model", AUTHOR)
    run_cli(repo, "task", "add", "T2", "--title", "T2 fixture", "--globs", "b.py", "--needs", "T1")
    _work(repo, "T2", "b.py", "b\n")
    run_cli(repo, "merge", "T2", "--model", AUTHOR)
    forge.merge_as_human(2)
    forge.merge_as_human(1)
    run_cli(repo, "pr", "sync")
    st = _state(repo)
    assert (st.items["T1"].state, st.items["T2"].state) == ("done", "done")


def test_abandoning_an_item_with_an_open_request_is_refused(pr_repo):
    repo, _forge, _ = pr_repo
    _work(repo, "T1", "a.py", "a\n")
    run_cli(repo, "merge", "T1", "--model", AUTHOR)
    code, _out, err = run_cli(repo, "abandon", "T1", "--reason", "x")
    assert code == 3 and "open request" in err, err
    code, _out, _err = run_cli(repo, "abandon", "T1", "--reason", "x", "--force")
    assert code == 0


def test_an_unreachable_forge_is_asked_once_not_once_per_request(pr_repo):
    repo, forge, _ = pr_repo
    for t, f in (("T1", "a.py"), ("T2", "b.py")):
        _work(repo, t, f, f"{t}\n")
        run_cli(repo, "merge", t, "--model", AUTHOR)
    forge.set(offline=True, calls=[])
    code, out, _ = run_cli(repo, "--json", "pr", "sync")
    assert code == 2
    assert len(forge.st["calls"]) == 1, forge.st["calls"]
    assert "not asked: T2" in json.loads(out)["unavailable"][0]


def test_a_closed_release_request_frees_the_version(gitflow_pr):
    repo, forge, _ = gitflow_pr
    _git(repo, "checkout", "-q", "develop")
    _commit(repo, "a.py", "a\n", "feat: a")
    _git(repo, "push", "-q", "origin", "develop")
    code, _out, err = run_cli(repo, "--json", "version", "cut")
    assert code == 0, err
    assert _state(repo).pending_releases, "release request not recorded"
    forge.edit(1, state="CLOSED")
    run_cli(repo, "pr", "sync")
    assert not _state(repo).pending_releases, "a closed release is re-polled forever"


def test_a_merged_release_request_is_tagged_and_sent_back_from_production(gitflow_pr):
    repo, forge, remote = gitflow_pr
    _git(repo, "checkout", "-q", "develop")
    _commit(repo, "a.py", "a\n", "feat: a")
    _git(repo, "push", "-q", "origin", "develop")
    run_cli(repo, "version", "cut")
    forge.merge_as_human(1)
    code, _out, err = run_cli(repo, "--json", "pr", "sync")
    assert code == 0, err
    assert _git(repo, "cat-file", "-t", "v0.1.0") == "tag"
    assert (
        subprocess.run(
            ["git", "--git-dir", str(remote), "rev-parse", "v0.1.0"], capture_output=True
        ).returncode
        == 0
    ), "the tag was not pushed"
    back = forge.pr(2)
    assert (back["head"], back["base"]) == ("main", "develop"), back


def test_abandoning_a_done_item_refuses_instead_of_crashing(repo):
    """Pre-existing, found while adding the REVIEW refusal beside it: the refusal passed
    `reason=` as a wire field to `O.refused`, whose own parameter is `reason`, so the
    command died with a TypeError (exit 1) and the refusal was never shown."""
    from conftest import finish

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture")
    code, _out, err = finish(repo, "T1")
    assert code == 0, err
    code, _out, err = run_cli(repo, "abandon", "T1", "--reason", "x")
    assert code == 3, err
    assert "already done" in err and "Traceback" not in err


def test_a_promotion_in_pr_mode_is_a_request_into_the_environment(pr_repo):
    """GitLab flow's deploy approval: the promotion's request, into the environment
    branch, approved by a person -- and merged by ddflow only once it is."""
    repo, forge, remote = pr_repo
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('environments = ["production"]\n')
    _git(repo, "branch", "production")
    _git(repo, "push", "-q", "origin", "production")
    _work(repo, "T1", "a.py", "a\n")
    run_cli(repo, "merge", "T1", "--model", AUTHOR)
    forge.merge_as_human(1)
    run_cli(repo, "pr", "sync")
    code, out, err = run_cli(repo, "--json", "promote", "add", "production")
    assert code == 0, err
    pid = json.loads(out)["id"]
    code, out, err = run_cli(repo, "--json", "claim", pid)
    assert code == 0, err
    assert json.loads(out)["base"] == "origin/production"
    assert json.loads(out)["port"]["status"] == "clean", json.loads(out)["port"]
    pass_pipeline(repo, pid)
    code, out, err = run_cli(repo, "--json", "merge", pid)
    assert code == 0, err
    assert forge.pr(2)["base"] == "production"
    forge.approve(2)
    run_cli(repo, "pr", "sync")
    assert _state(repo).items[pid].state == "done"
    assert (
        subprocess.run(
            ["git", "--git-dir", str(remote), "cat-file", "-e", "production:a.py"]
        ).returncode
        == 0
    ), "the environment branch on the forge must have the work"


def test_queue_ejection_not_reported_when_queue_unknown():
    """When the merge queue couldn't be read due to transient failure, do not report ejection.

    Bug B79402e967e: _report_queue incorrectly reports queue_ejected when:
    - PR was previously queued (was_queued=True)
    - PR is still open (state="open")
    - Queue info couldn't be read (queue_known=False)
    - Queue appears empty (queue="")

    This is a transient failure (rate limit, network) not an actual ejection.
    """
    # PR was previously queued
    it = Item(id="T1", kind="task", pr=FG.PRInfo(number=1, state="open", queue="QUEUED"))
    it.pr.queue_position = 1

    # Queue info couldn't be read (transient failure)
    info = FG.PRInfo(
        number=1, state="open", queue="", queue_known=False, url="http://example.com/pr/1"
    )

    # Report queue status - should NOT report ejection
    rep = SyncReport()
    _report_queue(it, info, moved=False, was_queued=True, rep=rep)

    # Bug: this incorrectly reports queue_ejected when queue_known=False
    assert not any(c.what == "queue_ejected" for c in rep.changes), (
        "Should not report ejection when queue info couldn't be read (queue_known=False)"
    )


def test_pr_event_data_carries_queue_known():
    """B79402e967e: the logged pr.synced event records that the queue could not be read.

    The projection does not fold the field (the sync decides from the live PRInfo); this
    only pins that the event log says an empty queue was unread, not empty.
    """
    unread = FG.PRInfo(number=1, state="open", queue="", queue_known=False)
    assert unread.event_data("github")["queue_known"] is False
    assert FG.PRInfo(number=1, state="open").event_data("github")["queue_known"] is True
