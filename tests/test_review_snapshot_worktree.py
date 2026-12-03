"""Command reviews use a snapshot of the change captured at the start."""

from __future__ import annotations

import json
import shlex
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

import pytest
from conftest import run_cli
from helpers import git_raw, item_of

from ddflow.api.review import delta as review_delta
from ddflow.api.review import review
from ddflow.api.review import run as review_api
from ddflow.services import review as review_service
from ddflow.services.review import engine


def _claim_change(repo: Path, command: str) -> Path:
    code, out, err = run_cli(repo, "init")
    assert code == 0, out + err
    (repo / ".ddflow" / "config.toml").write_text(
        '[[reviewer]]\nname = "r"\nkind = "command"\n'
        f"command = {json.dumps(command)}\n"
        'model = "cmd-model"\ngates = ["critic"]\n'
    )
    git_raw(repo, "add", "-A")
    git_raw(repo, "commit", "-qm", "ddflow")
    code, out, err = run_cli(repo, "task", "add", "T1", "--title", "add a", "--globs", "a.py")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "claim", "T1")
    assert code == 0, out + err
    tree = repo / ".ddflow" / "worktrees" / "T1"
    (tree / "a.py").write_text("VALUE = 1\n")
    git_raw(tree, "add", "a.py")
    git_raw(tree, "commit", "-qm", "add a")
    return tree


def test_author_commit_during_command_review_does_not_invalidate_snapshot(
    repo, tmp_path, monkeypatch
):
    seen = tmp_path / "reviewer-seen.txt"
    request = tmp_path / "reviewer-request.txt"
    command = (
        f"(git rev-parse HEAD; pwd; cat a.py) > {shlex.quote(str(seen))}; "
        f"cat > {shlex.quote(str(request))}; "
        "printf 'STATUS: NO FINDINGS\\n'"
    )
    tree = _claim_change(repo, command)
    initial_sha = git_raw(tree, "rev-parse", "HEAD").strip()
    (tree / "a.py").write_text("VALUE = 2\n")
    capture = review_api._capture_review_edits
    start = engine._RUNNER.start
    committed = False
    author_lock = Lock()

    def capture_then_author_saves(*args, **kwargs):
        captured = capture(*args, **kwargs)
        (tree / "a.py").write_text("VALUE = 3\n")
        return captured

    def start_with_author_commit(*args, **kwargs):
        nonlocal committed
        with author_lock:
            if not committed:
                (tree / "a.py").write_text("VALUE = 4\n")
                git_raw(tree, "add", "a.py")
                git_raw(tree, "commit", "-qm", "continue author work")
                committed = True
        return start(*args, **kwargs)

    monkeypatch.setattr(review_api, "_capture_review_edits", capture_then_author_saves)
    monkeypatch.setattr(engine._RUNNER, "start", start_with_author_commit)
    result = review(repo, item="T1", called_from=repo)

    assert result.ok, result.reason
    assert result.data["outcome"] == "passed"
    reviewed_sha, cwd, value = seen.read_text().splitlines()
    assert reviewed_sha == initial_sha
    assert value == "VALUE = 2"
    assert "+VALUE = 2" in request.read_text()
    assert "+VALUE = 3" not in request.read_text()
    assert Path(cwd).resolve() != tree.resolve()
    assert not Path(cwd).exists()
    assert (tree / "a.py").read_text() == "VALUE = 4\n"


def test_command_writes_are_still_detected_in_the_snapshot(repo):
    tree = _claim_change(repo, "printf 'VALUE = 9\\n' > a.py; printf 'STATUS: NO FINDINGS\\n'")
    result = review(repo, item="T1", called_from=repo)

    assert result.data["outcome"] == "unavailable"
    assert "reviewer tool changed git state" in result.data["text"]
    assert (tree / "a.py").read_text() == "VALUE = 1\n"


def test_explicit_commit_review_uses_that_commit_without_current_draft(repo, tmp_path):
    seen = tmp_path / "reviewer-seen.txt"
    command = (
        f"(git rev-parse HEAD; cat a.py) > {shlex.quote(str(seen))}; "
        "printf 'STATUS: NO FINDINGS\\n'"
    )
    tree = _claim_change(repo, command)
    reviewed_sha = git_raw(tree, "rev-parse", "HEAD").strip()
    (tree / "a.py").write_text("VALUE = 2\n")
    git_raw(tree, "add", "a.py")
    git_raw(tree, "commit", "-qm", "newer item commit")
    (tree / "a.py").write_text("VALUE = 3\n")

    result = review(repo, item="T1", commit=reviewed_sha, called_from=repo)

    assert result.ok, result.reason
    assert result.data["outcome"] == "passed"
    assert seen.read_text().splitlines() == [reviewed_sha, "VALUE = 1"]
    oid = git_raw(repo, "rev-parse", f"{reviewed_sha}:a.py").strip()
    evidence = item_of(repo).gates["critic"].evidence
    assert evidence["reviewed_paths"]["a.py"] == f"100644 {oid}"
    assert (tree / "a.py").read_text() == "VALUE = 3\n"


def test_missing_item_worktree_reviews_its_recorded_branch(repo, tmp_path):
    seen = tmp_path / "reviewer-seen.txt"
    command = (
        f"(git rev-parse HEAD; cat a.py) > {shlex.quote(str(seen))}; "
        "printf 'STATUS: NO FINDINGS\\n'"
    )
    tree = _claim_change(repo, command)
    reviewed_sha = git_raw(tree, "rev-parse", "HEAD").strip()
    git_raw(repo, "worktree", "remove", str(tree))
    (repo / "a.py").write_text("VALUE = 9\n")
    git_raw(repo, "add", "a.py")
    git_raw(repo, "commit", "-qm", "different primary contents")

    result = review(repo, item="T1", called_from=repo)

    assert result.ok, result.reason
    assert result.data["outcome"] == "passed"
    assert seen.read_text().splitlines() == [reviewed_sha, "VALUE = 1"]
    oid = git_raw(repo, "rev-parse", f"{reviewed_sha}:a.py").strip()
    evidence = item_of(repo).gates["critic"].evidence
    assert evidence["reviewed_paths"]["a.py"] == f"100644 {oid}"
    assert (repo / "a.py").read_text() == "VALUE = 9\n"


def _primary_review(repo: Path, command: str) -> None:
    code, out, err = run_cli(repo, "init")
    assert code == 0, out + err
    (repo / ".ddflow" / "config.toml").write_text(
        "[worktree]\nenabled = false\n[review]\ndelta_default = true\n"
        '[[reviewer]]\nname = "r"\nkind = "command"\n'
        f"command = {json.dumps(command)}\n"
        'model = "cmd-model"\ngates = ["critic"]\n'
    )
    git_raw(repo, "add", "-A")
    git_raw(repo, "commit", "-qm", "ddflow")
    code, out, err = run_cli(repo, "task", "add", "T1", "--title", "add files", "--globs", "*.py")
    assert code == 0, out + err


def test_full_primary_snapshot_keeps_both_staged_and_untracked_additions(repo, tmp_path):
    seen = tmp_path / "files"
    request = tmp_path / "request"
    command = (
        f"cat staged.py draft.py > {shlex.quote(str(seen))}; "
        f"cat > {shlex.quote(str(request))}; "
        "printf 'STATUS: NO FINDINGS\\n'"
    )
    _primary_review(repo, command)
    (repo / "staged.py").write_text("STAGED = 1\n")
    git_raw(repo, "add", "staged.py")
    (repo / "draft.py").write_text("DRAFT = 2\n")

    result = review(repo, item="T1", called_from=repo)

    assert result.ok, result.reason
    assert seen.read_text().splitlines() == ["STAGED = 1", "DRAFT = 2"]
    assert "+STAGED = 1" in request.read_text()
    assert "+DRAFT = 2" in request.read_text()
    assert git_raw(repo, "diff", "--cached", "--name-only").splitlines() == ["staged.py"]
    assert (
        git_raw(repo, "ls-files", "--others", "--exclude-standard", "--", "draft.py")
        == "draft.py\n"
    )


def test_automatic_primary_delta_snapshot_excludes_untracked_draft(repo, tmp_path):
    seen = tmp_path / "files"
    request = tmp_path / "request"
    command = (
        f"ls *.py > {shlex.quote(str(seen))}; "
        f"cat > {shlex.quote(str(request))}; "
        "printf 'STATUS: NO FINDINGS\\n'"
    )
    _primary_review(repo, command)
    (repo / "a.py").write_text("VALUE = 1\n")
    git_raw(repo, "add", "a.py")
    first = review(repo, item="T1", called_from=repo)
    assert first.ok, first.reason
    git_raw(repo, "commit", "-qm", "first change")
    (repo / "a.py").write_text("VALUE = 2\n")
    (repo / "draft.py").write_text("DRAFT = 2\n")

    result = review(repo, item="T1", called_from=repo)

    assert result.ok, result.reason
    assert "[review].delta_default" in result.data["text"]
    assert seen.read_text().splitlines() == ["a.py"]
    assert "+VALUE = 2" in request.read_text()
    assert "draft.py" not in request.read_text()


def test_missing_snapshot_local_dependency_is_unavailable(repo):
    tree = _claim_change(repo, "test -f .local-tool && printf 'STATUS: NO FINDINGS\\n'")
    (tree / ".gitignore").write_text(".local-tool\n")
    (tree / ".local-tool").write_text("local-only fixture\n")

    result = review(repo, item="T1", called_from=repo)

    assert result.data["outcome"] == "unavailable"
    assert (tree / ".local-tool").is_file()


def test_command_snapshot_omits_untracked_linked_draft_and_names_it(repo, tmp_path):
    request = tmp_path / "request"
    command = (
        f"cat > {shlex.quote(str(request))}; test ! -e draft.py && printf 'STATUS: NO FINDINGS\\n'"
    )
    tree = _claim_change(repo, command)
    (tree / "draft.py").write_text("DRAFT = 2\n")

    result = review(repo, item="T1", called_from=repo)

    assert result.ok, result.reason
    assert "draft.py" not in request.read_text()
    evidence = item_of(repo).gates["critic"].evidence
    assert "from a detached snapshot of" in evidence["diff_source"]
    assert "untracked, not reviewed: draft.py" in evidence["diff_source"]
    assert "draft.py" not in evidence["reviewed_paths"]


def test_http_review_records_path_before_author_saves_after_diff(repo, monkeypatch):
    tree = _claim_change(repo, "unused")
    config = repo / ".ddflow" / "config.toml"
    config.write_text(
        '[[reviewer]]\nname = "r"\nkind = "openai"\n'
        'base_url = "http://127.0.0.1:1/v1"\nmodel = "gemini-2.5-pro"\n'
        'gates = ["critic"]\n'
    )
    path = tree / "a.py"
    path.write_text("VALUE = 2\n")
    reviewed_oid = git_raw(tree, "hash-object", "a.py").strip()
    diff_for = review_delta.diff_for

    def save_after_diff(*args, **kwargs):
        diff = diff_for(*args, **kwargs)
        path.write_text("VALUE = 3\n")
        return diff

    def fake_http_result(reviewer, diff, *_args, **_kwargs):
        assert "+VALUE = 2" in diff
        assert "+VALUE = 3" not in diff
        return review_service.ReviewResult(
            reviewer.name,
            reviewer.model,
            reviewer.resolved_family(),
            status=review_service.REVIEWED,
            requested=[1],
            reviewed=[1],
        )

    monkeypatch.setattr(review_delta, "diff_for", save_after_diff)
    monkeypatch.setattr(review_service, "review", fake_http_result)

    result = review(repo, item="T1", called_from=repo)

    assert result.ok, result.reason
    evidence = item_of(repo).gates["critic"].evidence
    assert evidence["reviewed_paths"]["a.py"] == f"100644 {reviewed_oid}"
    assert path.read_text() == "VALUE = 3\n"


def test_http_review_diff_and_path_evidence_agree_when_author_saves_before_diff(
    repo, monkeypatch
):
    tree = _claim_change(repo, "unused")
    (repo / ".ddflow" / "config.toml").write_text(
        '[[reviewer]]\nname = "r"\nkind = "openai"\n'
        'base_url = "http://127.0.0.1:1/v1"\nmodel = "gemini-2.5-pro"\n'
        'gates = ["critic"]\n'
    )
    path = tree / "a.py"
    path.write_text("VALUE = 2\n")
    reviewed_oid = git_raw(tree, "hash-object", "a.py").strip()
    diff_for = review_delta.diff_for

    def save_before_diff(*args, **kwargs):
        path.write_text("VALUE = 3\n")
        return diff_for(*args, **kwargs)

    seen = []

    def fake_http_result(reviewer, diff, *_args, **_kwargs):
        seen.append(diff)
        return review_service.ReviewResult(
            reviewer.name,
            reviewer.model,
            reviewer.resolved_family(),
            status=review_service.REVIEWED,
            requested=[1],
            reviewed=[1],
        )

    monkeypatch.setattr(review_delta, "diff_for", save_before_diff)
    monkeypatch.setattr(review_service, "review", fake_http_result)

    result = review(repo, item="T1", called_from=repo)

    assert result.ok, result.reason
    assert "+VALUE = 2" in seen[0] and "+VALUE = 3" not in seen[0]
    evidence = item_of(repo).gates["critic"].evidence
    assert evidence["reviewed_paths"]["a.py"] == f"100644 {reviewed_oid}"


def test_snapshot_setup_failure_records_unavailable_without_running_tool(repo, monkeypatch):
    _claim_change(repo, "unused")

    @contextmanager
    def fail_snapshot(*_args, **_kwargs):
        yield None, "could not create the command reviewer snapshot (test fixture)"

    def unexpected_tool(*_args, **_kwargs):
        raise AssertionError("the command reviewer was invoked")

    monkeypatch.setattr(review_api, "_reviewer_snapshot", fail_snapshot)
    monkeypatch.setattr(review_service, "review", unexpected_tool)

    result = review(repo, item="T1", called_from=repo)

    assert result.data["outcome"] == "unavailable"
    assert "could not create the command reviewer snapshot" in result.data["text"]


@pytest.mark.parametrize("ref_kind", ("worktree", "commit", "branch"))
def test_command_snapshot_contains_submodule_at_reviewed_gitlink(repo, tmp_path, ref_kind):
    module = tmp_path / "local-module"
    nested = tmp_path / "nested-module"
    for fixture in (module, nested):
        fixture.mkdir()
        git_raw(fixture, "init", "--quiet", "--initial-branch=main")
        git_raw(fixture, "config", "user.name", "Fixture")
        git_raw(fixture, "config", "user.email", "fixture@example.invalid")
    (nested / "data.txt").write_text("nested module\n")
    git_raw(nested, "add", "data.txt")
    git_raw(nested, "commit", "-qm", "nested payload")
    git_raw(module, "-c", "protocol.file.allow=always", "submodule", "add", str(nested), "inner")
    (module / "payload.txt").write_text("reviewed module\n")
    git_raw(module, "add", "payload.txt")
    git_raw(module, "commit", "-qm", "submodule payload")
    seen = tmp_path / "module-seen"
    command = (
        "(pwd && git -C vendor/sample rev-parse --show-toplevel "
        f"&& cat vendor/sample/payload.txt vendor/sample/inner/data.txt) > {shlex.quote(str(seen))} && "
        "printf 'STATUS: NO FINDINGS\\n'"
    )
    tree = _claim_change(repo, command)
    git_raw(
        tree, "-c", "protocol.file.allow=always", "submodule", "add", str(module), "vendor/sample"
    )
    git_raw(tree, "commit", "-qm", "register submodule")
    git_raw(
        tree, "-c", "protocol.file.allow=always", "submodule", "update", "--init", "--recursive"
    )
    author_module = tree / "vendor" / "sample"
    original = git_raw(author_module, "rev-parse", "HEAD")
    ref = {}
    if ref_kind == "commit":
        ref["commit"] = git_raw(tree, "rev-parse", "HEAD").strip()
    elif ref_kind == "branch":
        ref["branch"] = git_raw(tree, "branch", "--show-current").strip()

    result = review(repo, item="T1", called_from=repo, **ref)

    assert result.ok, result.reason
    checkout, module_root, *payloads = seen.read_text().splitlines()
    assert Path(module_root) == Path(checkout) / "vendor" / "sample"
    assert payloads == ["reviewed module", "nested module"]
    assert not Path(checkout).exists()
    assert git_raw(author_module, "rev-parse", "HEAD") == original
