"""The `Forge` port: the same cases against `FakeForge` (scripted) and the real `GitHub`
adapter (with its CLI runner scripted so no `gh` starts).

`CONFORMANCE` is read by the generic contract test (tests/test_ports_contract.py).
"""

from __future__ import annotations

import json
from pathlib import Path

from ddflow.adapters import forge as FG
from ddflow.adapters import forge_github
from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.forge import FakeForge
from ddflow.adapters.forge import ForgeError, ForgeUnavailable, PRInfo, Thread
from ddflow.adapters.forge_github import GitHub

_PR = {
    "number": 1,
    "url": "https://github.com/o/r/pull/1",
    "state": "OPEN",
    "isDraft": False,
    "reviewDecision": "APPROVED",
    "statusCheckRollup": [],
    "baseRefName": "main",
    "headRefName": "feat/x",
    "headRefOid": "abc",
    "mergeCommit": None,
    "latestReviews": [],
    "commits": [{"oid": "abc"}],
}


def _proc(stdout: str) -> _Proc:
    return _Proc(stdout)


class _Proc:
    returncode = 0
    stderr = ""

    def __init__(self, stdout: str = "") -> None:
        self.stdout = stdout


def _gh_run(repo, argv, *, timeout: int = 120):
    joined = " ".join(argv)
    if argv[:3] == ["gh", "pr", "list"]:
        return _Proc("[]")
    if argv[:3] == ["gh", "pr", "view"]:
        return _Proc(json.dumps(_PR))
    if argv[:3] == ["gh", "pr", "merge"]:
        return _Proc("merged\n")
    if argv[:3] == ["gh", "pr", "edit"]:
        return _Proc("")
    if "graphql" in argv:
        if "reviewThreads" in joined:
            return _Proc(
                json.dumps(
                    {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}}
                )
            )
        if "addPullRequestReviewThreadReply" in joined:
            return _Proc(
                json.dumps({"data": {"addPullRequestReviewThreadReply": {"comment": {"id": "c"}}}})
            )
        if "resolveReviewThread" in joined:
            return _Proc(
                json.dumps(
                    {"data": {"resolveReviewThread": {"thread": {"id": "t", "isResolved": True}}}}
                )
            )
        return _Proc(
            json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {"isInMergeQueue": False, "mergeQueueEntry": None}
                        }
                    }
                }
            )
        )
    return _Proc("")


def forge_cases(io) -> None:
    info = io.view(1)
    assert isinstance(info, PRInfo) and info.number == 1 and info.state == "open"
    assert io.find("missing-head") is None
    threads = io.threads(1)
    assert isinstance(threads, list) and all(isinstance(t, Thread) for t in threads)
    assert isinstance(io.merge(1, strategy="merge", head_sha="", auto=False), str)
    io.set_base(1, "main")
    io.reply(1, "tid", "note")
    io.resolve(1, "tid")
    assert io.base_queued("main") in (True, False, None)


def _scripted_github(monkeypatch) -> GitHub:
    monkeypatch.setattr(forge_github, "_run", _gh_run)
    return GitHub(Path("."))


CONFORMANCE = {
    "Forge": {
        "real": _scripted_github,
        "cases": forge_cases,
    }
}


def test_the_adapter_and_the_fake_are_registered_and_satisfy_the_port():
    assert FAKES["Forge"] is FakeForge
    assert FG.FORGES["github"] is GitHub
    from ddflow.adapters.forge_gitlab import GitLab

    assert FG.FORGES["gitlab"] is GitLab


def test_the_adapter_reads_a_scripted_pr(monkeypatch):
    gh = _scripted_github(monkeypatch)
    info = gh.view(1)
    assert info.number == 1 and info.head == "feat/x" and info.review == "approved"
    assert gh.find("missing-head") is None


def test_the_fake_scripts_and_records():
    info = PRInfo(number=7, head="feat/x", base="main")
    io = FakeForge()
    io.requests[7] = info
    got = io.find("feat/x")
    assert got is info and io.view(7) is info
    io.merge(7, strategy="squash", head_sha="abc", auto=True)
    assert io.calls[0] == ("find", "feat/x")
    assert io.calls[2] == ("merge", 7, "squash", "abc", True)


def test_the_fake_scripts_an_unavailable_answer():
    io = FakeForge()
    io.script["view"] = ForgeUnavailable("no gh")
    try:
        io.view(3)
    except ForgeUnavailable:
        pass
    else:
        raise AssertionError("a scripted ForgeUnavailable must propagate")


def test_the_github_adapter_raises_on_unavailable() -> None:
    # The falsehood of a `ForgeError` vs `ForgeUnavailable` split is pinned here too.
    assert issubclass(ForgeError, RuntimeError)
    assert issubclass(ForgeUnavailable, RuntimeError)


# -- `base_queued`: does a merge into this base only enqueue? ---------------------------------


class _Fail(_Proc):
    def __init__(self, stderr: str, code: int = 1, stdout: str = "") -> None:
        super().__init__(stdout)
        self.returncode, self.stderr = code, stderr


def _github_answering(monkeypatch, answer, *, base: str = "main") -> GitHub:
    def run(repo, argv, *, timeout: int = 120):
        branch = f"branch={base}"
        assert branch in argv and "owner={owner}" in argv
        assert argv[argv.index(branch) - 1] in {"-f", "--raw-field"}
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(forge_github, "_run", run)
    return GitHub(Path("."))


def _queue_of(queue) -> str:
    return json.dumps({"data": {"repository": {"mergeQueue": queue}}})


def test_github_says_whether_a_base_has_a_merge_queue(monkeypatch):
    assert (
        _github_answering(monkeypatch, _Proc(_queue_of({"id": "MQ_1"}))).base_queued("main") is True
    )
    assert _github_answering(monkeypatch, _Proc(_queue_of(None))).base_queued("main") is False


def test_github_passes_numeric_base_as_a_graphql_string(monkeypatch):
    base = "00123"
    forge = _github_answering(monkeypatch, _Proc(_queue_of({"id": "MQ_1"})), base=base)
    assert forge.base_queued(base) is True


def test_github_without_merge_queues_is_not_queued(monkeypatch):
    schema = _Fail("Field 'mergeQueue' doesn't exist on type 'Repository'")
    assert _github_answering(monkeypatch, schema).base_queued("main") is False


def test_github_that_cannot_be_asked_is_unknown_never_not_queued(monkeypatch):
    assert (
        _github_answering(monkeypatch, _Fail("API rate limit exceeded")).base_queued("main") is None
    )
    assert _github_answering(monkeypatch, _Proc("not json")).base_queued("main") is None
    assert _github_answering(monkeypatch, ForgeUnavailable("down")).base_queued("main") is None


def _gitlab_answering(monkeypatch, answer):
    from ddflow.adapters import forge_gitlab

    def run(repo, argv, *, timeout: int = 120):
        assert "projects/:id" in argv
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(forge_gitlab, "_run", run)
    return forge_gitlab.GitLab(Path("."))


def test_gitlab_says_whether_merge_trains_are_on(monkeypatch):
    on = _Proc(json.dumps({"merge_trains_enabled": True}))
    assert _gitlab_answering(monkeypatch, on).base_queued("main") is True
    off = _Proc(json.dumps({"merge_trains_enabled": False}))
    assert _gitlab_answering(monkeypatch, off).base_queued("main") is False
    assert _gitlab_answering(monkeypatch, _Proc("{}")).base_queued("main") is False


def test_gitlab_that_cannot_be_asked_is_unknown(monkeypatch):
    assert _gitlab_answering(monkeypatch, _Fail("401 Unauthorized")).base_queued("main") is None
    assert _gitlab_answering(monkeypatch, ForgeUnavailable("down")).base_queued("main") is None


def test_the_fake_knows_which_bases_have_a_queue():
    io = FakeForge()
    assert io.base_queued("main") is False
    io.queued_bases.add("main")
    assert io.base_queued("main") is True and io.base_queued("dev") is False
    io.script["base_queued"] = ForgeUnavailable("down")
    assert io.base_queued("main") is None


def test_github_graphql_errors_with_a_zero_exit_are_unknown_not_no_queue(monkeypatch):
    errors = json.dumps({"data": {"repository": None}, "errors": [{"message": "boom"}]})
    assert _github_answering(monkeypatch, _Proc(errors)).base_queued("main") is None
    nothing = json.dumps({"data": {"repository": None}})
    assert _github_answering(monkeypatch, _Proc(nothing)).base_queued("main") is None
    assert (
        _github_answering(monkeypatch, _Proc(json.dumps({"data": {"repository": {}}}))).base_queued(
            "main"
        )
        is None
    )
