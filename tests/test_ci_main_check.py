"""Post-merge health of the base: `[ci].on_merge`, `ci.result`, `ddflow ci record` (B-ci-main-check)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from conftest import run_cli
from helpers import git as _git
from helpers import state as _state

from ddflow.api import ci as A
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import ci as CI
from ddflow.services.ci import remote as Remote


@pytest.fixture
def fake_precommit(tmp_path, monkeypatch):
    """A `pre-commit` that fails while BAD.txt exists and records the SKIP it was given."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pc = bin_dir / "pre-commit"
    pc.write_text(
        "#!/bin/sh\n"
        'echo "$SKIP" > "$TMPDIR_SKIP" 2>/dev/null\n'
        "if [ -e BAD.txt ]; then echo 'ruff check.....................Failed'; exit 1; fi\n"
        "echo 'ruff check.....................Passed'\n"
    )
    pc.chmod(pc.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return pc


def _project(repo, *, bad=False):
    run_cli(repo, "init")
    (repo / ".pre-commit-config.yaml").write_text("repos: []\n")
    if bad:
        (repo / "BAD.txt").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    return _git(repo, "rev-parse", "HEAD")


def test_a_failing_base_is_recorded_and_files_one_bug_and_fix_task_per_check(repo, fake_precommit):
    sha = _project(repo, bad=True)
    out = A.check_after_merge(repo, sha=sha, item="T1")
    assert out["status"] == "failed" and out["failed"] == ["ruff check"]
    assert out["bugs"] == [CI.bug_id("ruff check")]
    st = _state(repo)
    assert st.ci_results[-1]["stage"] == "merge" and st.ci_results[-1]["ok"] is False
    bug = st.bugs[CI.bug_id("ruff check")]
    assert bug.open and bug.fix_task and bug.fix_task in st.items
    # the same failure on the next merge is the same bug, not a second one
    again = A.check_after_merge(repo, sha=sha, item="T2")
    assert again["bugs"] == [] and len([b for b in _state(repo).bugs if b.startswith("Bci-")]) == 1


def test_a_check_that_fails_again_after_its_bug_was_fixed_is_a_new_bug(repo, fake_precommit):
    sha = _project(repo, bad=True)
    A.check_after_merge(repo, sha=sha)
    EventLog(repo).append("bug.fixed", CI.bug_id("ruff check"), {"sha": sha})
    assert not _state(repo).bugs[CI.bug_id("ruff check")].open
    out = A.check_after_merge(repo, sha=sha)
    assert out["bugs"] == [f"{CI.bug_id('ruff check')}-{sha[:7]}"]


def test_a_healthy_base_is_recorded_and_files_nothing(repo, fake_precommit):
    sha = _project(repo)
    out = A.check_after_merge(repo, sha=sha)
    assert out["status"] == "passed" and out["bugs"] == []
    st = _state(repo)
    assert st.ci_results[-1]["ok"] is True and not st.bugs


def test_on_merge_off_runs_nothing_and_records_nothing(repo, fake_precommit):
    sha = _project(repo, bad=True)
    (repo / ".ddflow" / "config.toml").write_text('[ci]\non_merge = "off"\n')
    assert A.check_after_merge(repo, sha=sha) == {}
    assert _state(repo).ci_results == []


def test_an_unknown_on_merge_mode_is_said_not_ignored(repo, fake_precommit):
    sha = _project(repo)
    (repo / ".ddflow" / "config.toml").write_text('[ci]\non_merge = "sometimes"\n')
    # An enum knob's unknown value is named when the FILE loads -- on stderr, in
    # `unknown_knobs`, by `doctor` -- and the knob takes its strictest value, the one
    # that checks most (D-enum-fallback-strict); a write of it is refused outright.
    cfg = Config.load(repo)
    (entry,) = [k for k in cfg.unknown_knobs if k.startswith("ci.on_merge = 'sometimes'")]
    assert "'full'" in entry and cfg.ci.on_merge == "full"
    with pytest.raises(ValueError, match="off, fast, full"):
        Config.check({"ci": {"on_merge": "sometimes"}})
    assert A.check_after_merge(repo, sha=sha)["status"] == "passed"


def test_a_project_without_a_ci_command_is_left_alone(repo):
    run_cli(repo, "init")
    assert A.check_after_merge(repo) == {}
    assert _state(repo).ci_results == []


def test_fast_skips_the_test_hooks_of_the_default_command_and_full_does_not(repo, fake_precommit):
    _project(repo)
    cfg = Config.load(repo)
    assert cfg.ci.on_merge == "fast"
    assert CI.main_command(repo, cfg)[0].startswith(f"SKIP={CI.FAST_SKIP} pre-commit run")
    cfg.ci.on_merge = "full"
    assert CI.main_command(repo, cfg)[0].startswith("pre-commit run")
    cfg.ci.on_merge, cfg.ci.command = "fast", "make check"
    assert CI.main_command(repo, cfg)[0] == "make check"  # the operator's command, as written


def test_b38f45faabc_full_default_command_runs_the_manual_slow_tier_once(repo):
    """The full canary includes the configured slow tier; fast and selected runs do not."""
    _project(repo)
    (repo / ".pre-commit-config.yaml").write_text(
        "default_stages: [pre-push, manual]\n"
        "repos:\n"
        "  - repo: local\n"
        "    hooks:\n"
        "      - id: tests\n"
        "        name: tests\n"
        "        entry: pytest tests/ -m 'not slow'\n"
        "        language: system\n"
        "      - id: compat-slow\n"
        "        name: compat slow\n"
        "        entry: pytest tests/compat -m slow\n"
        "        language: system\n"
        "        stages: [manual]\n"
        "      - id: scenarios-slow\n"
        "        name: scenarios slow\n"
        "        entry: pytest tests/test_scenarios.py -m slow\n"
        "        language: system\n"
        "        stages: [manual]\n"
    )
    cfg = Config.load(repo)
    cfg.ci.on_merge = "full"
    command, _ = CI.main_command(repo, cfg)
    assert command.count("--hook-stage manual --all-files") == 2
    assert "pre-commit run compat-slow --hook-stage manual --all-files" in command
    assert "pre-commit run scenarios-slow --hook-stage manual --all-files" in command
    assert "compat-slow scenarios-slow" not in command
    assert "pre-commit run tests --hook-stage manual" not in command
    cfg.ci.on_merge = "fast"
    fast, _ = CI.main_command(repo, cfg)
    assert "--hook-stage manual" not in fast


def test_b38f45faabc_project_config_composes_the_manual_slow_tier():
    root = Path(__file__).resolve().parents[1]
    cfg = Config.load(root)
    command = CI.with_slow_tier(root, cfg, CI.DEFAULT_COMMAND)
    assert command.count("--hook-stage manual --all-files") == 3
    assert command.count("pre-commit run ") == 4
    for hook in ("compat-slow", "scenarios-slow", "mcp-conformance-slow"):
        assert f"pre-commit run {hook} --hook-stage manual --all-files" in command
    assert command.startswith(f"{CI.DEFAULT_COMMAND} && ")

    parsed = yaml.safe_load((root / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    configured = {
        hook["id"]: hook
        for remote in parsed["repos"]
        for hook in remote.get("hooks", [])
        if "id" in hook
    }
    expected = {
        "compat-slow": "pytest tests/compat -m slow",
        "scenarios-slow": "pytest tests/test_scenarios.py -m slow",
        "mcp-conformance-slow": "scripts/ci/mcp-conformance run --fetch",
    }
    for hook, entry in expected.items():
        assert configured[hook]["stages"] == ["manual"]
        assert entry in configured[hook]["entry"]


def test_b38f45faabc_default_manual_stage_selects_only_the_slow_hook(repo):
    _project(repo)
    (repo / ".pre-commit-config.yaml").write_text(
        "default_stages: [manual]\n"
        "repos:\n"
        "  - repo: local\n"
        "    hooks:\n"
        "      - id: ordinary\n"
        "        name: ordinary\n"
        "        entry: ruff check .\n"
        "        language: system\n"
        "        stages: [pre-push]\n"
        "      - id: docs-slow\n"
        "        name: documentation slow\n"
        "        entry: pytest tests/test_docs.py -m slow\n"
        "        language: system\n"
    )
    command = CI.with_slow_tier(repo, Config.load(repo), CI.DEFAULT_COMMAND)
    assert "pre-commit run docs-slow --hook-stage manual --all-files" in command
    assert "pre-commit run ordinary --hook-stage manual" not in command
    assert "scenarios-slow" not in command and "mcp-conformance-slow" not in command


def test_b1e45e50a6b_push_alias_hook_is_not_appended_to_the_slow_tier(repo):
    _project(repo)
    (repo / ".pre-commit-config.yaml").write_text(
        "repos:\n"
        "  - repo: local\n"
        "    hooks:\n"
        "      - id: already-ordinary\n"
        "        name: already in the ordinary tier\n"
        "        entry: pytest tests/compat -m slow\n"
        "        language: system\n"
        "        stages: [manual, push]\n"
        "      - id: manual-only\n"
        "        name: manual only\n"
        "        entry: pytest tests/test_scenarios.py -m slow\n"
        "        language: system\n"
        "        stages: [manual]\n"
    )
    command = CI.with_slow_tier(repo, Config.load(repo), CI.DEFAULT_COMMAND)
    assert "pre-commit run manual-only --hook-stage manual --all-files" in command
    assert "pre-commit run already-ordinary --hook-stage manual" not in command


def test_b8ee54ac72f_declared_github_forge_uses_gh_without_a_github_url(monkeypatch):
    cfg = Config()
    cfg.flow.forge = "github"
    head = "a" * 40

    def fetch(*_args, **_kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                [
                    {
                        "databaseId": 1,
                        "workflowName": "ci",
                        "headSha": head,
                        "status": "completed",
                        "conclusion": "success",
                        "updatedAt": "2026-11-25T12:00:00Z",
                    }
                ]
            ),
            stderr="",
        )

    monkeypatch.setattr(Remote.P, "capture", fetch)
    got = Remote.remote_result(Path("/repo"), cfg, head=head, branch="main")
    assert got is not None and got.status == "passed"


def test_b38f45faabc_remote_check_uses_the_latest_completed_run_of_the_head():
    head = "a" * 40
    rows = [
        {
            "workflowName": "ci",
            "headSha": "b" * 40,
            "status": "completed",
            "conclusion": "success",
            "updatedAt": "2026-11-25T12:00:00Z",
        },
        {"workflowName": "ci", "headSha": head, "status": "in_progress", "conclusion": ""},
        {
            "workflowName": "ci",
            "headSha": head,
            "status": "completed",
            "conclusion": "success",
            "updatedAt": "2026-11-25T10:00:00Z",
        },
        {
            "workflowName": "ci",
            "headSha": head,
            "status": "completed",
            "conclusion": "failure",
            "updatedAt": "2026-11-25T11:00:00Z",
        },
    ]

    def fetch(*_args, **_kwargs):
        return SimpleNamespace(returncode=0, stdout=json.dumps(rows), stderr="")

    remote = getattr(CI, "remote_result", lambda *_a, **_k: None)
    got = remote(Path("/repo"), Config(), head=head, branch="main", fetch=fetch)
    assert got is not None and got.status == "failed" and got.sha == head
    assert [c.id for c in got.checks if not c.ok] == ["github ci"]


def test_b38f45faabc_unfinished_remote_workflow_is_not_a_green_main():
    head = "a" * 40
    rows = [
        {"workflowName": "tests", "headSha": head, "status": "completed", "conclusion": "success"},
        {
            "workflowName": "compat",
            "headSha": head,
            "status": "completed",
            "conclusion": "success",
            "updatedAt": "2026-11-25T10:00:00Z",
        },
        {"workflowName": "compat", "headSha": head, "status": "in_progress", "conclusion": ""},
    ]

    def fetch(*_args, **_kwargs):
        return SimpleNamespace(returncode=0, stdout=json.dumps(rows), stderr="")

    assert CI.remote_result(Path("/repo"), Config(), head=head, branch="main", fetch=fetch) is None


def test_b38f45faabc_github_startup_failure_is_red():
    head = "a" * 40
    rows = [
        {
            "workflowName": "ci",
            "headSha": head,
            "status": "completed",
            "conclusion": "startup_failure",
        }
    ]

    def fetch(*_args, **_kwargs):
        return SimpleNamespace(returncode=0, stdout=json.dumps(rows), stderr="")

    got = CI.remote_result(Path("/repo"), Config(), head=head, branch="main", fetch=fetch)
    assert got is not None and got.status == "failed"


def test_b38f45faabc_malformed_remote_run_ids_are_no_evidence_not_an_exception():
    head = "a" * 40
    rows = [
        {
            "databaseId": "not-an-integer",
            "workflowName": "ci",
            "headSha": head,
            "status": "completed",
            "conclusion": "success",
        }
    ]

    def fetch(*_args, **_kwargs):
        return SimpleNamespace(returncode=0, stdout=json.dumps(rows), stderr="")

    assert CI.remote_result(Path("/repo"), Config(), head=head, branch="main", fetch=fetch) is None


def _github_rows(*runs: tuple[int | None, int, str, str]):
    """gh's answer for one head: (workflow id, run id, conclusion, updatedAt), all named "ci"."""
    head = "a" * 40
    rows = [
        {
            "databaseId": run, "workflowName": "ci", "headSha": head, "status": "completed",
            "conclusion": conclusion, "updatedAt": at,
            **({} if workflow is None else {"workflowDatabaseId": workflow}),
        }
        for workflow, run, conclusion, at in runs
    ]  # fmt: skip

    def fetch(argv, **_kwargs):
        assert "workflowDatabaseId" in argv[-1]
        return SimpleNamespace(returncode=0, stdout=json.dumps(rows), stderr="")

    return CI.remote_result(Path("/repo"), Config(), head=head, branch="main", fetch=fetch)


@pytest.mark.parametrize("ids", [(7, 8), (None, None)], ids=["distinct", "unidentified"])
def test_b38f45faabc_a_same_named_workflow_cannot_hide_anothers_failure(ids):
    """Two workflow files may share a display name; without an id nothing is collapsed."""
    got = _github_rows(
        (ids[0], 1, "failure", "2026-11-25T10:00:00Z"),
        (ids[1], 2, "success", "2026-11-25T11:00:00Z"),
    )
    assert got is not None and got.status == "failed"
    assert [c.ok for c in got.checks if c.id.startswith("github ci")].count(False) == 1


def test_b38f45faabc_two_same_named_failed_workflows_keep_two_check_ids():
    """The check id is what a bug is filed under: one repair per workflow."""
    got = _github_rows(
        (7, 1, "failure", "2026-11-25T10:00:00Z"), (8, 2, "failure", "2026-11-25T11:00:00Z")
    )
    assert got is not None and sorted(c.id for c in got.checks) == [
        "github ci [7]",
        "github ci [8]",
    ]


def test_b38f45faabc_a_newer_run_of_the_same_workflow_replaces_the_older_one():
    got = _github_rows(
        (7, 1, "failure", "2026-11-25T10:00:00Z"), (7, 2, "success", "2026-11-25T11:00:00Z")
    )
    assert got is not None and got.status == "passed"


def test_ci_record_writes_the_outcome_a_hook_saw_with_its_failing_checks(repo, tmp_path):
    run_cli(repo, "init")
    report = tmp_path / "out.txt"
    report.write_text("ruff check.......Failed\nbandit.......Passed\n")
    code, out, _ = run_cli(
        repo, "ci", "record", "--stage", "pre-push", "--result", "failed", "--report", str(report)
    )
    assert code == 0, out
    last = _state(repo).ci_results[-1]
    assert last["stage"] == "pre-push" and not last["ok"]
    assert [c["id"] for c in last["checks"] if not c["ok"]] == ["ruff check"]
    assert run_cli(repo, "ci", "record", "--stage", "pre-push")[0] == 1  # no --result
    assert run_cli(repo, "ci", "record", "--stage", "nope", "--result", "passed")[0] != 0
    json.dumps(last)


def test_a_failed_check_keeps_the_hooks_output_tail(repo, tmp_path):
    """A red merge must say WHAT failed: each failing hook's own output is its detail, so a
    later read of the ci.result can tell why (B-post-merge-ci-failure-carries-no-detail)."""
    run_cli(repo, "init")
    report = tmp_path / "out.txt"
    report.write_text(
        "gitleaks.......Failed\n"
        "- exit code: 1\n"
        "finding: secret in file.txt\n"
        "bandit.......Skipped\n"
        "doc8.......Passed\n"
    )
    code, out, _ = run_cli(
        repo, "ci", "record", "--stage", "merge", "--result", "failed", "--report", str(report)
    )
    assert code == 0, out
    checks = _state(repo).ci_results[-1]["checks"]
    gitleaks = next(c for c in checks if c["id"] == "gitleaks")
    assert not gitleaks["ok"] and "secret in file.txt" in gitleaks["detail"]
    # a Skipped hook ends the failed hook's output; its own lines are not the failure's detail
    assert "bandit" not in gitleaks["detail"]
    assert [c["id"] for c in checks if not c["ok"]] == ["gitleaks"]


def test_b38f45faabc_default_full_canary_re_resolves_on_the_tested_tree(repo, monkeypatch):
    sha = _project(repo)
    (repo / ".ddflow" / "config.toml").write_text('[ci]\non_merge = "full"\n')
    seen = {}

    def run(_repo, _cfg, **kwargs):
        seen.update(kwargs)
        return CI.Result("passed", sha=sha)

    monkeypatch.setattr(CI, "run", run)
    out = A.check_after_merge(repo, sha=sha)
    assert out["status"] == "passed"
    assert seen["command"] == ""  # CI.run resolves against its scratch worktree, not repo.
    assert seen["full"] is True


def test_the_merge_verb_reports_the_base_health(repo, fake_precommit):
    _project(repo, bad=True)
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "w.txt")
    assert run_cli(repo, "claim", "T1")[0] == 0
    wt = fold(EventLog(repo).read_all(), strict=False).items["T1"].worktree
    wt = (repo / wt).resolve()
    (wt / "w.txt").write_text("w\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "work")
    code, out, err = run_cli(repo, "--json", "merge", "T1")
    assert '"post_merge_check"' in out and CI.bug_id("ruff check") in out, (
        code,
        out[-600:],
        err[-300:],
    )


def test_the_pre_push_hook_reports_its_outcome_to_ddflow(repo, fake_precommit, tmp_path):
    """The hook runs the checks in a scratch worktree and `ddflow ci record`s how it went."""
    sha = _project(repo, bad=True)
    shim = tmp_path / "bin" / "ddflow"
    shim.write_text(f'#!/bin/sh\nexec {sys.executable} -m ddflow --repo "{repo}" "$@"\n')
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    hook = Path(__file__).resolve().parents[1] / "scripts" / "ci" / "pre-push"
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
    }
    p = subprocess.run(
        ["bash", str(hook), "origin"],
        input=f"refs/heads/main {sha} refs/heads/main {'0' * 40}\n",
        cwd=repo, env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert p.returncode == 1, p.stdout + p.stderr  # a failed hook still refuses the push
    last = _state(repo).ci_results[-1]
    assert last["stage"] == "pre-push" and not last["ok"] and last["sha"] == sha
    assert [c["id"] for c in last["checks"] if not c["ok"]] == ["ruff check"]


def test_a_regression_that_keeps_failing_across_merges_is_one_open_bug(repo, fake_precommit):
    sha = _project(repo, bad=True)
    A.check_after_merge(repo, sha=sha)
    first = CI.bug_id("ruff check")
    EventLog(repo).append("bug.fixed", first, {"sha": sha})
    second = A.check_after_merge(repo, sha=sha)["bugs"]
    third = A.check_after_merge(repo, sha=sha[::-1])["bugs"]  # a later merge, still failing
    assert len(second) == 1 and third == []
    assert len([b for b in _state(repo).bugs.values() if b.open]) == 1


def test_long_check_ids_with_a_shared_prefix_are_different_bugs():
    a = "tests/test_services/test_ci.py::test_main_command_off"
    b = "tests/test_services/test_ci.py::test_main_command_full"
    assert CI.bug_id(a) != CI.bug_id(b) and CI.bug_id(a) == CI.bug_id(a)


def test_main_command_says_there_is_none_when_off(repo, fake_precommit):
    _project(repo)
    cfg = Config.load(repo)
    cfg.ci.on_merge = "off"
    assert CI.main_command(repo, cfg) == ("", "[ci].on_merge is off")


def test_the_merge_report_names_the_fix_task_only_when_one_was_filed(repo, fake_precommit):
    sha = _project(repo, bad=True)
    out = A.check_after_merge(repo, sha=sha)
    bug = out["bugs"][0]
    assert out["fix_tasks"][bug] == _state(repo).bugs[bug].fix_task != ""
    (repo / ".ddflow" / "config.toml").write_text("[bugs]\nfile_task = false\n")
    EventLog(repo).append("bug.fixed", bug, {"sha": sha})
    again = A.check_after_merge(repo, sha=sha)
    assert again["bugs"] and again["fix_tasks"] == {}


def test_on_merge_is_documented():
    from ddflow.config import KNOB_DOCS

    assert KNOB_DOCS.get("ci.on_merge")
