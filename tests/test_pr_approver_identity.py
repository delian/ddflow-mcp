"""SH-bot-approval-guard: `pr sync` merges only on a PERSON's approval.

With ``[flow].pr_merge = "on_approval"`` a request approved only by a bot (Claude Approvals,
any app), by its own author, or by the login ddflow's forge CLI acts as must NOT merge
(D-claude-ship-answers-2026-11-24 (5)). `PRInfo` carries each approver's login and kind
through the forge port; a forge that cannot say who approved counts nobody.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from conftest import pass_pipeline, run_cli
from fakeforge import STATE_ENV, Forge, install
from helpers import git as _git
from helpers import state_as_reader as _state

from ddflow.adapters import forge_github, forge_gitlab
from ddflow.adapters.fakes.forge import FakeForge
from ddflow.adapters.forge import Approval, PRInfo
from ddflow.core import pr_approvers as PA
from ddflow.core.model import REVIEW

AUTHOR = "claude-opus-5"


# -- the pure rule ------------------------------------------------------------------


def test_a_bot_approval_alone_counts_for_nobody():
    v = PA.judge([("claude[bot]", PA.USER)], author="op", viewer="op")
    assert not v.ok and "bot only" in v.reason and v.bots == ("claude[bot]",)
    v = PA.judge([("claude", PA.BOT)], author="op", viewer="op")
    assert not v.ok, "the forge's own word 'Bot' must count even without the [bot] suffix"


def test_gitlab_bot_users_are_bots():
    assert PA.is_bot("project_42_bot_0123abcd")
    assert PA.is_bot("group_7_bot")
    assert not PA.is_bot("robot-alice")


def test_author_and_own_login_never_count_case_insensitively():
    v = PA.judge([("Op", PA.USER), ("LANE", PA.USER)], author="op", viewer="lane")
    assert not v.ok
    assert dict(v.ignored) == {"Op": "author", "LANE": "own login"}


def test_a_person_counts_and_the_allow_list_only_narrows():
    assert PA.judge([("alice", PA.USER)], author="op", viewer="op").counted == ("alice",)
    v = PA.judge([("alice", PA.USER)], author="op", viewer="op", allowed=["Bob"])
    assert not v.ok and "pr_approvers" in v.reason
    v = PA.judge(
        [("bob", PA.USER), ("claude[bot]", PA.BOT)], author="op", viewer="op", allowed=["BOB"]
    )
    assert v.counted == ("bob",)


def test_unknown_approvers_count_for_nobody():
    v = PA.judge([("alice", PA.USER)], author="op", viewer="op", known=False)
    assert not v.ok and "could not say" in v.reason


# -- the adapters carry logins and kinds ---------------------------------------------


def _gh_answer(reviews, viewer="operator", author="operator"):
    return {
        "data": {
            "viewer": {"login": viewer},
            "repository": {
                "pullRequest": {
                    "author": {"__typename": "User", "login": author},
                    "latestOpinionatedReviews": {"nodes": reviews},
                }
            },
        }
    }


def test_github_reads_approvers_of_the_current_head_with_their_kind():
    nodes = [
        {
            "state": "APPROVED",
            "commit": {"oid": "h2"},
            "author": {"__typename": "Bot", "login": "claude"},
        },
        {
            "state": "APPROVED",
            "commit": {"oid": "h1"},
            "author": {"__typename": "User", "login": "old"},
        },
        {
            "state": "COMMENTED",
            "commit": {"oid": "h2"},
            "author": {"__typename": "User", "login": "c"},
        },
        {
            "state": "APPROVED",
            "commit": {"oid": "h2"},
            "author": {"__typename": "User", "login": "alice"},
        },
    ]
    info = PRInfo(number=1, review="approved", head_sha="h2")
    forge_github._apply_approvers(info, _gh_answer(nodes, viewer="lane", author="op"))
    assert info.approvals_known
    assert [(a.login, a.kind) for a in info.approvals] == [("claude", "bot"), ("alice", "user")]
    assert (info.author, info.viewer) == ("op", "lane")


def test_github_an_unreadable_answer_leaves_approvers_unknown():
    info = PRInfo(number=1, review="approved", head_sha="h2")
    forge_github._apply_approvers(info, {"data": {}})
    assert not info.approvals_known


def test_gitlab_reads_approved_by_usernames_and_marks_bots(monkeypatch, tmp_path):
    answers = {
        "projects/:id/merge_requests/7": {
            "iid": 7,
            "state": "opened",
            "sha": "h",
            "author": {"username": "op"},
        },
        "projects/:id/merge_requests/7/approvals": {
            "approved": True,
            "approved_by": [
                {"user": {"id": 4, "username": "project_9_bot_ab12"}},
                {"user": {"id": 5, "username": "svc"}},
                {"user": {"id": 6, "username": "alice"}},
            ],
        },
        "user": {"username": "lane"},
        "projects/:id/merge_requests/7/versions": [
            {"head_commit_sha": "h", "created_at": "2026-11-26T10:00:00.000Z"},
            {"head_commit_sha": "old", "created_at": "2026-11-25T10:00:00.000Z"},
        ],
        "projects/:id/merge_requests/7/notes": [
            _note(u, "2026-11-26T11:00:00.000Z") for u in ("project_9_bot_ab12", "svc", "alice")
        ],
        # an entity without `bot` would be "unknown"; a bot user by its name shape says False
        # here on purpose: core still reads the login's shape
        "users/4": {"id": 4, "username": "project_9_bot_ab12", "bot": False},
        "users/5": {"id": 5, "username": "svc", "bot": True},  # the payload lacks `bot`
        "users/6": {"id": 6, "username": "alice", "bot": False},
    }
    gl = forge_gitlab.GitLab(tmp_path)
    monkeypatch.setattr(gl, "_api", lambda *a, what: answers[a[2]])
    info = gl.view(7)
    assert info.review == "approved" and info.approvals_known
    # The adapter carries the forge's own word; the login's shape is core's to read.
    assert [(a.login, a.kind) for a in info.approvals] == [
        ("project_9_bot_ab12", "user"),
        ("svc", "bot"),
        ("alice", "user"),
    ]
    assert (info.author, info.viewer) == ("op", "lane")
    v = PA.judge(
        [(a.login, a.kind) for a in info.approvals], author=info.author, viewer=info.viewer
    )
    assert v.counted == ("alice",) and set(v.bots) == {"project_9_bot_ab12", "svc"}


def _verdict(info: PRInfo) -> PA.Verdict:
    return PA.judge(
        [(a.login, a.kind, a.at) for a in info.approvals],
        author=info.author,
        viewer=info.viewer,
        known=info.approvals_known,
        head_at=info.head_at,
        note=info.approvals_note,
    )


def _note(user: str, when: str, body: str = "approved this merge request") -> dict:
    return {"system": True, "body": body, "author": {"username": user}, "created_at": when}


def _gitlab(monkeypatch, tmp_path, *, notes, versions):
    answers = {
        "projects/:id/merge_requests/7": {
            "iid": 7,
            "state": "opened",
            "sha": "h",
            "author": {"username": "op"},
        },
        "projects/:id/merge_requests/7/approvals": {
            "approved": True,
            "approved_by": [{"user": {"id": 6, "username": "alice"}}],
        },
        "user": {"username": "lane"},
        "users/6": {"id": 6, "username": "alice", "bot": False},
        "projects/:id/merge_requests/7/versions": versions,
        "projects/:id/merge_requests/7/notes": notes,
    }
    gl = forge_gitlab.GitLab(tmp_path)
    monkeypatch.setattr(gl, "_api", lambda *a, what: answers[a[2]])
    return gl.view(7)


def test_gitlab_an_approval_of_an_older_head_does_not_count(monkeypatch, tmp_path):
    """GitLab names no commit per approval and keeps approvals across a push unless the
    project resets them: an approval given before the current head was pushed is stale."""
    versions = [
        {"head_commit_sha": "h", "created_at": "2026-11-26T10:00:00Z"},
        {"head_commit_sha": "old", "created_at": "2026-11-25T10:00:00Z"},
    ]
    stale = _gitlab(
        monkeypatch, tmp_path, versions=versions, notes=[_note("alice", "2026-11-25T12:00:00Z")]
    )
    assert stale.approvals_known and stale.head_at == "2026-11-26T10:00:00Z"
    assert [(a.login, a.at) for a in stale.approvals] == [("alice", "2026-11-25T12:00:00Z")]
    v = _verdict(stale)
    assert dict(v.ignored) == {"alice": "approval of an older head"}
    assert not v.ok
    fresh = _gitlab(
        monkeypatch, tmp_path, versions=versions, notes=[_note("alice", "2026-11-26T10:30:00Z")]
    )
    assert _verdict(fresh).counted == ("alice",)
    unknown_head = _gitlab(
        monkeypatch, tmp_path, notes=[], versions=[{"head_commit_sha": "other", "created_at": "x"}]
    )
    assert not unknown_head.approvals_known
    not_system = _gitlab(
        monkeypatch,
        tmp_path,
        versions=versions,
        notes=[
            {
                "system": False,
                "body": "approved this merge request",
                "author": {"username": "alice"},
                "created_at": "2026-11-26T11:00:00Z",
            }
        ],
    )
    # A person's comment that reads like the note is not one: alice's approval is undated.
    assert dict(_verdict(not_system).ignored) == {
        "alice": "approval of the current head not datable"
    }


def test_gitlab_an_approval_too_far_back_to_date_is_unknown_not_absent(monkeypatch, tmp_path):
    """A chatty request pushes the approval note past the pages read: that is "could not
    tell" (unknown, nothing merges), never a known "nobody approved"."""
    versions = [{"head_commit_sha": "h", "created_at": "2026-11-26T10:00:00Z"}]
    chatter = [
        {
            "system": False,
            "body": "nit",
            "author": {"username": "claude"},
            "created_at": "2026-11-26T12:00:00Z",
        }
    ] * forge_gitlab.NOTES_PAGE
    info = _gitlab(monkeypatch, tmp_path, versions=versions, notes=chatter)
    assert info.review == "approved" and info.approvals_known
    assert [(a.login, a.at) for a in info.approvals] == [("alice", "")]
    v = _verdict(info)
    assert not v.ok and "alice (approval of the current head not datable)" in v.reason


def test_an_undated_approval_does_not_void_a_dated_persons():
    """A lingering bot or stale approval GitLab cannot date is ignored, never a veto."""
    head = "2026-11-26T10:00:00Z"
    v = PA.judge(
        [("bob", PA.USER, "2026-11-26T10:05:00Z"), ("carol", PA.USER, ""), ("dan", PA.USER, "x")],
        author="op",
        viewer="lane",
        head_at=head,
    )
    assert v.counted == ("bob",)
    assert dict(v.ignored) == {
        "carol": "approval of the current head not datable",
        "dan": "approval of the current head not datable",
    }


def test_the_reason_for_unknown_approvers_reaches_the_verdict():
    v = PA.judge([], author="op", viewer="op", known=False, note="rate limited")
    assert "could not say" in v.reason and "rate limited" in v.reason


def test_gitlab_finds_the_current_head_on_a_later_versions_page(monkeypatch, tmp_path):
    page1 = [
        {"head_commit_sha": f"old{i}", "created_at": "2026-11-20T10:00:00Z"}
        for i in range(forge_gitlab.NOTES_PAGE)
    ]
    page2 = [{"head_commit_sha": "h", "created_at": "2026-11-26T10:00:00Z"}]

    def answer(*a, what):
        if a[2].endswith("/versions"):
            return page2 if "page=2" in a else page1
        return {
            "projects/:id/merge_requests/7": {"iid": 7, "state": "opened", "sha": "h"},
            "projects/:id/merge_requests/7/approvals": {
                "approved": True,
                "approved_by": [{"user": {"id": 6, "username": "alice"}}],
            },
            "user": {"username": "lane"},
            "users/6": {"id": 6, "username": "alice", "bot": False},
            "projects/:id/merge_requests/7/notes": [_note("alice", "2026-11-26T11:00:00Z")],
        }[a[2]]

    gl = forge_gitlab.GitLab(tmp_path)
    monkeypatch.setattr(gl, "_api", answer)
    info = gl.view(7)
    assert info.approvals_known and [a.login for a in info.approvals] == ["alice"]


def test_gitlab_versions_are_asked_a_full_page(monkeypatch, tmp_path):
    seen = []
    versions = [{"head_commit_sha": "h", "created_at": "2026-11-26T10:00:00Z"}]

    def record(*a, what):
        seen.append(a)
        return {
            "projects/:id/merge_requests/7": {"iid": 7, "state": "opened", "sha": "h"},
            "projects/:id/merge_requests/7/approvals": {
                "approved": True,
                "approved_by": [{"user": {"id": 6, "username": "alice"}}],
            },
            "user": {"username": "lane"},
            "users/6": {"id": 6, "username": "alice", "bot": False},
            "projects/:id/merge_requests/7/versions": versions,
            "projects/:id/merge_requests/7/notes": [_note("alice", "2026-11-26T11:00:00Z")],
        }[a[2]]

    gl = forge_gitlab.GitLab(tmp_path)
    monkeypatch.setattr(gl, "_api", record)
    assert [a.login for a in gl.view(7).approvals] == ["alice"]
    asked = next(a for a in seen if a[2].endswith("/versions"))
    assert f"per_page={forge_gitlab.NOTES_PAGE}" in asked


def test_gitlab_a_failed_lookup_or_too_many_approvers_is_unknown(monkeypatch, tmp_path):
    mr = {"iid": 7, "state": "opened", "sha": "h", "author": {"username": "op"}}
    many = {"approved": True, "approved_by": [{"user": {"username": f"u{i}"}} for i in range(21)]}
    gl = forge_gitlab.GitLab(tmp_path)
    calls = iter([mr, many])
    monkeypatch.setattr(gl, "_api", lambda *a, what: next(calls))
    info = gl.view(7)
    assert info.review == "approved" and not info.approvals_known

    one = {"approved": True, "approved_by": [{"user": {"id": 1, "username": "x"}}]}
    current = {
        "projects/:id/merge_requests/7/versions": [
            {"head_commit_sha": "h", "created_at": "2026-11-26T10:00:00Z"}
        ],
        "projects/:id/merge_requests/7/notes": [
            _note("x", "2026-11-26T11:00:00Z"),
            _note("noid", "2026-11-26T11:00:00Z"),
        ],
    }

    def answer(*a, what):
        if a[2] == "users/1":
            raise forge_gitlab.ForgeUnavailable("down")
        return {"projects/:id/merge_requests/7": mr, "user": {"username": "lane"}, **current}.get(
            a[2], one
        )

    monkeypatch.setattr(gl, "_api", answer)
    assert not gl.view(7).approvals_known

    # A lookup that answers but does not say "bot" true/false is unknown, never "user".
    for body in ({}, None, {"id": 1, "username": "x"}):
        answers = {"projects/:id/merge_requests/7": mr, "user": {"username": "lane"}, **current}
        monkeypatch.setattr(
            gl,
            "_api",
            lambda *a, what, body=body, answers=answers: (
                body if a[2] == "users/1" else answers.get(a[2], one)
            ),
        )
        assert not gl.view(7).approvals_known, body
    nameless = {"approved": True, "approved_by": [{"user": {"username": "noid"}}]}
    answers = {"projects/:id/merge_requests/7": mr, "user": {"username": "lane"}, **current}
    monkeypatch.setattr(gl, "_api", lambda *a, what: answers.get(a[2], nameless))
    assert not gl.view(7).approvals_known, "no id to look up: unknown"


def test_github_asks_for_opinionated_reviews_only():
    """`latestReviews` keeps a reviewer's LAST review whatever its state: an approval
    followed by a comment would vanish from it."""
    assert "latestOpinionatedReviews" in forge_github._GH_APPROVERS_QUERY


def test_the_fake_forge_carries_approvers():
    fake = FakeForge()
    fake.requests[1] = PRInfo(
        number=1,
        review="approved",
        approvals=[Approval("claude[bot]", "bot")],
        approvals_known=True,
    )
    assert fake.view(1).approvals[0].kind == "bot"


def test_a_prinfo_built_without_approvers_does_not_claim_to_know_them():
    assert PRInfo(number=1, review="approved").approvals_known is False


# -- end to end: pr sync against the fake gh ------------------------------------------


@pytest.fixture
def pr_repo(repo, tmp_path, monkeypatch):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    _git(repo, "remote", "add", "origin", str(remote))
    run_cli(repo, "init")
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('\n[flow]\nintegration = "pr"\nforge = "github"\n')
    _git(repo, "add", ".ddflow")
    _git(repo, "commit", "-qm", "chore: adopt ddflow")
    _git(repo, "push", "-q", "origin", "main")
    bindir, state = install(tmp_path, remote)
    monkeypatch.setenv("PATH", f"{bindir}:{Path('/usr/bin')}:{Path('/bin')}")
    monkeypatch.setenv(STATE_ENV, str(state))
    forge = Forge(state)
    forge.set(viewer="operator")
    return repo, forge


def _open(repo: Path, forge: Forge) -> None:
    run_cli(repo, "task", "add", "T1", "--title", "task item", "--globs", "a.py")
    code, out, err = run_cli(repo, "--json", "claim", "T1")
    assert code == 0, err
    tree = Path(json.loads(out)["worktree"])
    (tree / "a.py").write_text("a\n")
    _git(tree, "add", "a.py")
    _git(tree, "commit", "-qm", "feat: T1")
    pass_pipeline(repo, "T1", omit=("merge",))
    code, _out, err = run_cli(repo, "merge", "T1", "--model", AUTHOR)
    assert code == 0, err
    forge.edit(1, checks=[{"status": "COMPLETED", "conclusion": "SUCCESS"}], author="operator")


def _sync(repo: Path) -> dict:
    code, out, err = run_cli(repo, "--json", "pr", "sync")
    assert code == 0, err
    return json.loads(out)


def test_regression_a_request_approved_only_by_a_bot_does_not_merge(pr_repo):
    """The falsifier: on the unfixed code `review == approved` merged this."""
    repo, forge = pr_repo
    _open(repo, forge)
    forge.approve(1, login="claude", typename="Bot")
    body = _sync(repo)
    assert not forge.calls("pr", "merge"), "merged on a bot's approval"
    assert _state(repo).items["T1"].state == REVIEW
    assert "bot only" in body["waiting"][0]["note"]


def test_the_authors_or_ddflows_own_approval_does_not_merge(pr_repo):
    repo, forge = pr_repo
    _open(repo, forge)
    forge.approve(1, login="operator")  # the author, and the login gh acts as
    _sync(repo)
    forge.set(viewer="lane-bot-account")
    forge.approve(1, login="lane-bot-account")
    _sync(repo)
    assert not forge.calls("pr", "merge")
    assert _state(repo).items["T1"].state == REVIEW


def test_a_persons_approval_beside_a_bots_merges(pr_repo):
    repo, forge = pr_repo
    _open(repo, forge)
    forge.approve(1, login="claude", typename="Bot")
    forge.approve(1, login="alice", keep=True)
    _sync(repo)
    assert forge.calls("pr", "merge")
    assert _state(repo).items["T1"].state == "done"


def test_pr_approvers_narrows_who_counts(pr_repo):
    repo, forge = pr_repo
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('pr_approvers = ["bob"]\n')
    _open(repo, forge)
    forge.approve(1, login="alice")
    body = _sync(repo)
    assert not forge.calls("pr", "merge") and "pr_approvers" in body["waiting"][0]["note"]
    forge.approve(1, login="Bob")
    _sync(repo)
    assert _state(repo).items["T1"].state == "done"


def test_approvers_that_cannot_be_read_never_merge(pr_repo):
    repo, forge = pr_repo
    _open(repo, forge)
    forge.approve(1)
    forge.set(approvers_down=True)
    body = _sync(repo)
    assert not forge.calls("pr", "merge")
    assert "could not say" in body["waiting"][0]["note"]


def test_a_persons_approval_of_an_older_head_still_does_not_merge(pr_repo):
    repo, forge = pr_repo
    _open(repo, forge)
    forge.approve(1)
    reviews = forge.pr(1)["reviews"]
    reviews[0]["commit"] = {"oid": "0" * 40}
    forge.edit(1, reviews=reviews)
    _sync(repo)
    assert not forge.calls("pr", "merge")
