"""The ci gate: the pre-push checks run on the MERGE RESULT in a scratch worktree (B-ci-gate)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import commit as _commit
from helpers import git as _git

from ddflow.api import cirun as A
from ddflow.config import Config
from ddflow.services import ci as CI


@pytest.fixture
def fake_precommit(tmp_path, monkeypatch):
    """A `pre-commit` on PATH that reports like the real one and fails when BOTH a.txt and
    b.txt exist (an interaction no single branch can show), or when BAD.txt exists."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pc = bin_dir / "pre-commit"
    pc.write_text(
        "#!/bin/sh\n"
        "rc=0\n"
        "if [ -e BAD.txt ]; then echo 'ruff check.....................Failed'; rc=1; "
        "else echo 'ruff check.....................Passed'; fi\n"
        "if [ -e a.txt ] && [ -e b.txt ]; then echo 'no-a-with-b....................Failed'; rc=1; "
        "else echo 'no-a-with-b....................Passed'; fi\n"
        "echo 'bandit.....................Skipped'\n"
        "exit $rc\n"
    )
    pc.chmod(pc.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return pc


def _project(repo):
    run_cli(repo, "init")
    (repo / ".pre-commit-config.yaml").write_text("repos: []\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    return repo


def _branch(repo, name="work"):
    _git(repo, "switch", "-q", "-c", name)


def test_a_clean_branch_passes_and_reports_each_check(repo, fake_precommit):
    _project(repo)
    _branch(repo)
    _commit(repo, {"a.txt": "a\n"}, "work")
    res = CI.run(repo, Config.load(repo))
    assert res.ok and res.exit == 0
    assert {c.id: c.ok for c in res.checks} == {"ruff check": True, "no-a-with-b": True}


def test_a_failing_check_fails_the_gate_with_its_name(repo, fake_precommit):
    _project(repo)
    _branch(repo)
    _commit(repo, {"BAD.txt": "x\n"}, "work")
    res = CI.run(repo, Config.load(repo))
    assert res.status == "failed" and res.exit == 1
    assert [c.id for c in res.checks if not c.ok] == ["ruff check"]


def test_a_parallel_merge_interaction_is_caught_on_the_merge_result_not_the_branch(
    repo, fake_precommit
):
    """The branch adds b.txt, main meanwhile added a.txt: each is clean alone, the pair is not."""
    _project(repo)
    default = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _branch(repo)
    _commit(repo, {"b.txt": "b\n"}, "work")
    _git(repo, "switch", "-q", default)
    _commit(repo, {"a.txt": "a\n"}, "main moved on")
    _git(repo, "switch", "-q", "work")
    alone = CI.run(repo, Config.load(repo), base="HEAD")
    assert alone.ok, "the branch by itself is clean"
    assert CI.run(repo, Config.load(repo), base="__no_such_branch__").status == "failed"
    merged = CI.run(repo, Config.load(repo), base=default)
    assert merged.status == "failed" and merged.merged_with == default
    assert [c.id for c in merged.checks if not c.ok] == ["no-a-with-b"]


def test_a_branch_that_conflicts_with_the_base_fails_not_unavailable(repo, fake_precommit):
    _project(repo)
    default = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _commit(repo, {"f.txt": "base\n"}, "base file")
    _branch(repo)
    _commit(repo, {"f.txt": "branch\n"}, "branch edit")
    _git(repo, "switch", "-q", default)
    _commit(repo, {"f.txt": "main\n"}, "main edit")
    _git(repo, "switch", "-q", "work")
    res = CI.run(repo, Config.load(repo), base=default)
    assert res.status == "failed" and "does not merge" in res.reason


def test_no_precommit_binary_is_unavailable_never_a_pass(repo, monkeypatch, tmp_path):
    _project(repo)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    res = CI.run(repo, Config.load(repo))
    assert res.status == "unavailable" and res.exit == 2 and "not installed" in res.reason


def test_nothing_configured_is_unavailable(repo):
    run_cli(repo, "init")
    res = CI.run(repo, Config.load(repo))
    assert res.status == "unavailable" and "nothing to run" in res.reason


def test_a_process_killed_by_a_signal_is_unavailable_not_failed():
    """B512a5d7f35: a CI command killed from outside (subprocess return code is negative,
    e.g. -15 for SIGTERM) never reached a verdict, so the run is unavailable -- not a failed
    check that folds the killed hook into 'exit -15' with no failing tests."""
    from types import SimpleNamespace

    from ddflow.services.ci.runner import _result
    from ddflow.services.cmdrunner import CommandRun

    p = CommandRun(
        "ran",
        code=-15,
        out="ruff check.....................Passed\nFAILED tests/test_x.py::test_y\n",
    )
    res = _result(p, "", "pre-commit run", "sha0", "base0", None)
    assert res.status == "unavailable", res.status
    assert res.exit == 2
    assert "signal" in res.reason, res.reason
    assert not any(not c.ok for c in res.checks), res.checks
    assert res.failures == {}, res.failures

    # A selected-scope stage killed after the hooks passed must not read as a failed check either.
    scope = SimpleNamespace(
        tests=["test_x.py"],
        always=["test_y.py"],
        ok={"selected": False, "always": False},
        scope="selected",
        unran=set(),
        evidence=lambda sha: {},
        workers=None,
        admission=None,
    )
    killed_stage = CommandRun("ran", code=-15)
    res = _result(
        killed_stage,
        "ruff check.....................Passed\n",
        "pre-commit run",
        "sha0",
        "base0",
        scope,
    )
    assert res.status == "unavailable", res.status
    assert not any(not c.ok for c in res.checks), res.checks
    assert res.failures == {}, res.failures


def test_a_full_run_that_skipped_the_tests_hook_is_unavailable_not_passed():
    """B717b798547: a full-scope run on an empty diff skips the file-filtered `tests` hook, so
    only non-test hooks (gitleaks, lint) run and the run would read as passed vacuously. ``full``
    whose test hook was skipped must be unavailable (r-unavailable-not-pass)."""
    from types import SimpleNamespace

    from ddflow.services.ci.runner import _result
    from ddflow.services.cmdrunner import CommandRun

    full = SimpleNamespace(
        scope="full",
        evidence=lambda sha: {"scope": "full"},
        workers=None,
        admission=None,
    )
    skipped = CommandRun("ran", code=0, out="gitleaks.....................Passed\n")
    res = _result(skipped, "", "pre-commit run --hook-stage pre-push", "sha0", "base0", full)
    assert res.status == "unavailable", res.status
    assert "no test ran" in res.reason, res.reason

    tests_ran = CommandRun(
        "ran",
        code=0,
        out="gitleaks.....................Passed\ntests........................Passed\n",
    )
    res = _result(tests_ran, "", "pre-commit run --hook-stage pre-push", "sha0", "base0", full)
    assert res.status == "passed", res.status


def test_the_scratch_worktree_is_removed_and_the_tree_untouched(repo, fake_precommit):
    _project(repo)
    _branch(repo)
    _commit(repo, {"a.txt": "a\n"}, "work")
    before = _git(repo, "worktree", "list")
    CI.run(repo, Config.load(repo))
    assert _git(repo, "worktree", "list") == before
    assert not _git(repo, "status", "--porcelain", "--untracked-files=no")


def test_the_configured_command_wins_over_the_pre_commit_default(repo):
    _project(repo)
    (repo / ".ddflow" / "config.toml").write_text('[ci]\ncommand = "true"\n')
    res = CI.run(repo, Config.load(repo))
    assert res.ok and res.command == "true"
    (repo / ".ddflow" / "config.toml").write_text('[ci]\ncommand = "false"\n')
    res = CI.run(repo, Config.load(repo))
    assert res.status == "failed" and [c.id for c in res.checks] == ["command"]


def test_the_cli_and_the_tool_agree_and_exit_codes_follow_the_status(repo, fake_precommit):
    _project(repo)
    _branch(repo)
    _commit(repo, {"BAD.txt": "x\n"}, "work")
    code, out, _ = run_cli(repo, "--json", "ci", "run")
    body = json.loads(out)
    assert code == 1 and body["status"] == "failed" and body["checks"][0]["id"] == "ruff check"
    assert A.ci_tool(repo, action="run").data["status"] == "failed"
    code, out, _ = run_cli(repo, "ci", "status")
    assert code == 0 and "pre-commit run --hook-stage pre-push" in out and "available: yes" in out
    assert A.ci_tool(repo, action="status", base="x").exit == 3  # run-only argument


def test_the_ci_gate_is_a_command_gate_that_maps_exit_2_to_unavailable():
    from ddflow.services import gates as G

    g = G.DEFAULT_GATES["ci"]
    assert g.command == "ddflow ci run" and g.unavailable_exits == [2] and not g.required
    assert "ci" not in Config().gates.task_pipeline  # opt-in: not in every project's pipeline


def test_leading_environment_assignments_are_not_the_program():
    assert CI.tool_missing("SKIP=tests true") == ""
    assert (
        CI.tool_missing("A=1 B=2 definitely-not-installed-xyz run")
        == "definitely-not-installed-xyz"
    )
    assert CI.tool_missing("") == ""


def test_an_item_id_names_its_branch_and_the_cli_defaults_to_the_directorys_head(
    repo, fake_precommit
):
    """As a gate it runs in the item's worktree: the primary checkout's HEAD is main, not the work."""
    _project(repo)
    default = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "x.txt")
    wt = repo.parent / "wt-T1"
    _git(repo, "worktree", "add", "-q", "-b", "ddflow/T1", str(wt))
    _commit(wt, {"BAD.txt": "x\n"}, "T1 work")  # only the item's branch is bad
    assert CI.run(repo, Config.load(repo), ref=default).ok  # the primary checkout is clean
    run_cli(repo, "claim", "T1", "--no-worktree")
    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog

    EventLog(repo).append(
        "worktree.adopted", "T1", {"path": str(wt), "branch": "ddflow/T1", "base": ""}
    )
    assert fold(EventLog(repo).read_all(), strict=False).items["T1"].branch == "ddflow/T1"
    assert A.run(repo, ref="T1").data["status"] == "failed"
    proc = subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), "ci", "run"],
        cwd=wt, capture_output=True, text=True, check=False,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )  # fmt: skip
    assert proc.returncode == 1 and "ruff check" in proc.stdout, (proc.stdout, proc.stderr)


def test_a_shell_builtin_start_is_not_reported_as_a_missing_tool():
    assert CI.tool_missing("cd frontend && npm test") == ""


def test_the_shell_spawn_carries_its_bandit_justification():
    """bandit is a pre-push hook, not a test dependency: check the marker it keys on.

    The gate's own `shell=True` spawn failed `bandit -ll` on main (B7c31db560d). It now
    lives in `adapters/proc._popen_shell` (Bae64d4dc6b), which `proc_server.run_shell` spawns
    through; the CommandRunner calls that and ci.py reaches it without `shell=True`."""
    root = Path(__file__).resolve().parents[1]
    # the stage execution (where the CommandRunner is called) was split out of runner.py
    ci_src = "".join(
        (root / f"ddflow/services/ci/{name}.py").read_text("utf-8")
        for name in ("runner", "runner_stages")
    )
    assert "shell=True" not in ci_src and "CommandRunner()" in ci_src
    runner_src = (root / "ddflow/services/cmdrunner.py").read_text("utf-8")
    assert "shell=True" not in runner_src and "P.run_shell(" in runner_src
    src = (root / "ddflow/adapters/proc.py").read_text("utf-8")  # `_popen_shell`
    call = next(ln for ln in src.splitlines() if ln.strip().startswith("shell=True,"))
    assert "# nosec" in call and "B604" in call, "the shell=True line needs `# nosec B604` + why"
    server = (root / "ddflow/adapters/proc_server.py").read_text("utf-8")
    assert "_proc._popen_shell(" in server  # one boundary: test_arch_interfaces counts it


def test_an_unresolvable_default_base_is_unavailable_never_a_pass(
    repo, fake_precommit, monkeypatch
):
    """Ba08203b0f1: no base named and the default branch not resolvable ran the branch alone."""
    from ddflow.infra import worktree as W

    _project(repo)
    monkeypatch.setattr(W, "default_branch", lambda _repo: "__gone__")
    r = CI.run(repo, Config.load(repo))
    assert r.status == "unavailable" and "__gone__" in r.reason


def test_a_default_base_that_exists_only_as_a_remote_ref_is_still_merged(
    repo, fake_precommit, monkeypatch
):
    from ddflow.infra import worktree as W

    _project(repo)
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/trunk", head)
    monkeypatch.setattr(W, "default_branch", lambda _repo: "trunk")
    r = CI.run(repo, Config.load(repo))
    assert r.merged_with == "origin/trunk" and r.ok


def _item_with_ci(repo, monkeypatch, agent=""):
    monkeypatch.delenv(A.IN_GATE_ENV, raising=False)  # this suite may itself run inside a gate
    _project(repo)
    (repo / ".ddflow" / "config.toml").write_text(
        '[ci]\ncommand = "true"\n[gates]\ntask_pipeline = ["implement", "ci", "merge"]\n'
    )
    run_cli(repo, "phase", "add", "P1", "--title", "P1 fixture", "--globs", "src/**")
    run_cli(
        repo, "task", "add", "T1", "--title", "T1 fixture", "--phase", "P1", "--globs", "src/x.py"
    )
    code, out, err = run_cli(repo, "claim", "T1", agent=agent)
    assert code == 0, out + err


def _ci_gate(repo):
    _code, out, _ = run_cli(repo, "--json", "show", "T1")
    return json.loads(out)["gates"].get("ci", {})


def test_ci_run_records_the_ci_gate_with_the_commit_it_ran_against(repo, monkeypatch):
    """Bug Bec9936dc6b: `ddflow ci run` printed 'ci: passed' and recorded nothing."""
    _item_with_ci(repo, monkeypatch)
    res = A.run(repo, ref="T1")
    assert res.exit == 0 and res.data["recorded"]["ok"], res.data
    gate = _ci_gate(repo)
    assert gate["outcome"] == "passed", gate
    assert res.data["sha"][:12] in json.dumps(gate)


def test_ci_run_records_the_runs_elapsed_time(repo, monkeypatch):
    """Bug B28537b615d: `ddflow ci run` recorded the ci gate with no elapsed_s (and no
    gate.started), so `ddflow metrics` dropped the run for the gate-time figure. The run's
    own elapsed time is now recorded on the gate, and it reflects real process time, not
    merely a constant."""
    _item_with_ci(repo, monkeypatch)
    (repo / ".ddflow" / "config.toml").write_text(
        '[ci]\ncommand = "sleep 0.2; true"\n[gates]\ntask_pipeline = ["implement", "ci", "merge"]\n'
    )
    res = A.run(repo, ref="T1")
    assert res.exit == 0 and res.data["recorded"]["ok"], res.data
    ev = _ci_gate(repo)["evidence"]
    assert isinstance(ev.get("elapsed_s"), float) and ev["elapsed_s"] >= 0.1, ev


def test_a_nested_ci_run_inside_the_ci_gate_does_not_record_twice(repo, monkeypatch):
    _item_with_ci(repo, monkeypatch)
    monkeypatch.setenv(A.IN_GATE_ENV, "ci")
    res = A.run(repo, ref="T1")
    assert res.exit == 0 and "recorded" not in res.data
    assert not _ci_gate(repo).get("outcome")


def test_ci_run_from_the_items_worktree_records_its_ci_gate(repo, monkeypatch):
    """The reported case: no item id, just `ddflow ci run` standing in the item's worktree."""
    _item_with_ci(repo, monkeypatch)
    _, out, _ = run_cli(repo, "--json", "show", "T1")
    tree = Path(json.loads(out)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    head = _git(tree, "rev-parse", "HEAD").strip()
    res = A.run(repo, ref=head, called_from=tree)
    assert res.exit == 0 and res.data["recorded"]["item"] == "T1", res.data
    assert _ci_gate(repo)["outcome"] == "passed"


def test_a_run_inside_another_gate_still_records_the_ci_gate(repo, monkeypatch):
    """Only the ci gate records its own outcome; a suite run by unit_tests must not be muted."""
    _item_with_ci(repo, monkeypatch)
    monkeypatch.setenv(A.IN_GATE_ENV, "unit_tests")
    assert A.run(repo, ref="T1").data["recorded"]["ok"]


def test_the_tool_from_a_worktree_with_no_ref_checks_that_trees_head(repo, monkeypatch):
    _item_with_ci(repo, monkeypatch)
    _, out, _ = run_cli(repo, "--json", "show", "T1")
    tree = Path(json.loads(out)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    _commit(tree, {"w.txt": "w\n"}, "work")
    res = A.ci_tool(repo, action="run", called_from=tree)
    assert res.data["sha"] == _git(tree, "rev-parse", "HEAD").strip()


def _cli_in(tree, repo, *argv, agent=""):
    cmd = [sys.executable, "-m", "ddflow", *(["--repo", str(repo)] if repo else [])]
    cmd += ["--agent", agent] if agent else []
    return subprocess.run(
        [*cmd, "--json", "ci", "run", *argv], cwd=tree, capture_output=True, text=True,
        check=False, env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )  # fmt: skip


def test_ci_run_in_a_foreign_worktree_checks_the_primarys_head(repo, monkeypatch):
    """Bug B0c245a07a1: a subagent in its parent's worktree checked the parent's commit."""
    from ddflow.infra import worktree as W
    from ddflow.infra.log import EventLog

    _item_with_ci(repo, monkeypatch)
    _, out, _ = run_cli(repo, "--json", "show", "T1")
    tree = Path(json.loads(out)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    _commit(tree, {"w.txt": "w\n"}, "parent work")
    EventLog(repo, "parent").append(
        "worktree.adopted", "T1", {"path": W.store_path(repo, tree), "branch": "x", "base": ""}
    )
    primary = _git(repo, "rev-parse", "HEAD").strip()
    for with_repo in (True, False):
        proc = _cli_in(tree, repo if with_repo else None, agent="sub")
        body = json.loads(proc.stdout)
        assert body["sha"] == primary, (with_repo, proc.stdout, proc.stderr)
        assert "recorded" not in body


def test_ci_run_with_repo_from_a_worktree_still_checks_that_trees_head(repo, monkeypatch):
    _item_with_ci(repo, monkeypatch)
    _, out, _ = run_cli(repo, "--json", "show", "T1")
    tree = Path(json.loads(out)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    _commit(tree, {"w.txt": "w\n"}, "work")
    body = json.loads(_cli_in(tree, repo).stdout)
    assert body["sha"] == _git(tree, "rev-parse", "HEAD").strip()
    assert body["recorded"]["item"] == "T1"


def test_ci_run_with_no_ref_from_outside_the_items_tree_checks_the_holders_item_branch(
    repo, monkeypatch
):
    """Bug Be81c39acb8: from a tree that is no item's (a session's own checkout) `ci run`
    with no --ref reported main's sha and ran main's tests, not the claimed item's."""
    _item_with_ci(repo, monkeypatch, agent="holder-w")  # not the process default identity
    _, out, _ = run_cli(repo, "--json", "show", "T1")
    shown = json.loads(out)
    tree = Path(shown["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    _commit(tree, {"w.txt": "w\n"}, "work")
    holder = shown["lease"]["holder"]
    other = repo.parent / "elsewhere"
    other.mkdir()
    body = json.loads(_cli_in(other, repo, agent=holder).stdout)
    assert body["sha"] == _git(tree, "rev-parse", "HEAD").strip(), body
    assert body["recorded"]["item"] == "T1" and body["recorded"]["ok"], body
    gate = _ci_gate(repo)
    assert gate["outcome"] == "passed" and holder == "holder-w", (gate, holder)
    assert "holder-w" in json.dumps(gate), gate  # recorded under the caller, not a default id
    # a caller that holds no item still gets the repository's HEAD
    body = json.loads(_cli_in(other, repo, agent="nobody").stdout)
    assert body["sha"] == _git(repo, "rev-parse", "HEAD").strip(), body


def test_ci_run_as_a_gate_checks_the_tree_it_runs_in_not_another_item_the_agent_holds(
    repo, monkeypatch
):
    """Bug B-gate-run-ci-wrong-tree: `gate run <item> ci` ran on the HEAD of ANOTHER item's
    branch (the one live lease the caller held) when its own tree was not recognised as an
    item's. A gate runs in the tree it was given; that tree's HEAD is what is tested."""
    _item_with_ci(repo, monkeypatch, agent="other-w")
    run_cli(
        repo, "task", "add", "T2", "--title", "T2 fixture", "--phase", "P1", "--globs", "src/y.py"
    )
    code, out, err = run_cli(repo, "claim", "T2", agent="holder-w")
    assert code == 0, out + err
    _, out, _ = run_cli(repo, "--json", "show", "T1")
    tree = Path(json.loads(out)["worktree"])
    tree = tree if tree.is_absolute() else repo / tree
    _commit(tree, {"w.txt": "w\n"}, "T1 work")
    _, out, _ = run_cli(repo, "--json", "show", "T2")
    t2 = Path(json.loads(out)["worktree"])
    t2 = t2 if t2.is_absolute() else repo / t2
    _commit(t2, {"z.txt": "z\n"}, "T2 work")
    code, out, err = run_cli(repo, "release", "T1", agent="other-w")  # T1's lease lapses
    assert code == 0, out + err
    monkeypatch.setenv(A.IN_GATE_ENV, "ci")  # as `gate run ci` runs its command
    body = json.loads(_cli_in(tree, repo, agent="holder-w").stdout)
    assert body["sha"] == _git(tree, "rev-parse", "HEAD").strip(), body
    assert body["sha"] != _git(t2, "rev-parse", "HEAD").strip(), body


def test_a_gate_run_ignores_the_held_item_even_from_an_unrecognised_tree(
    repo, monkeypatch, tmp_path
):
    """Same bug: the escape must not depend on `where` being a worktree ddflow knows."""
    _item_with_ci(repo, monkeypatch, agent="holder-w")
    assert A.held_item(repo, "holder-w", tmp_path) == "T1"  # outside a gate: the held item
    monkeypatch.setenv(A.IN_GATE_ENV, "ci")
    assert A.held_item(repo, "holder-w", tmp_path) == ""
