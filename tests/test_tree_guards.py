"""The tree-guards tier: guards whose input is the whole tree run on the merged tree in every
selected ci (MR-tree-guards-tier).

Import-closure selection never picks such a test and the per-test cap keeps it out of the guard
tier, so main went red on a file over the size cap, a new agent literal or an unformatted file that
no item's ci had looked at. The set is data (`[ci].tree_guards`, `[ci].tree_guards_command`)."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from conftest import run_cli
from helpers import git as _git

from ddflow.api import cirun as A
from ddflow.api import gate_baseline as GB
from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services import ci_scope as CS
from ddflow.services.ci import guards as GD
from ddflow.services.ci import runner_stages as RS
from ddflow.services.ci import tree_guards as TG
from ddflow.services.cmdrunner import TIMEOUT, CommandRun, CommandRunner
from ddflow.services.gates import baseline as BL
from ddflow.services.gates import baseline_red as BR

BIN = Path(sys.executable).parent
SUITE = "pytest tests/ -q"
SIZE = "tests/test_file_size_ratchet.py"
LITERALS = "tests/test_arch_literals.py"

HOOKS = f"""\
repos:
  - repo: local
    hooks:
      - id: ruff-format
        name: ruff format --check
        entry: ruff format --check
        language: system
        types_or: [python]
      - id: tests
        name: tests
        entry: {sys.executable} -m pytest tests/ -q -p no:cacheprovider
        language: system
"""
SIZE_GUARD = """\
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_file_is_over_the_cap():
    big = [p.name for p in sorted(ROOT.glob("pkg/*.py")) if p.stat().st_size > 400]
    assert not big, big
"""
LITERAL_GUARD = """\
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_agent_literal():
    texts = {p.name: p.read_text() for p in sorted(ROOT.glob("pkg/*.py"))}
    named = [name for name, text in texts.items() if "some-agent" in text]
    assert not named, named
"""
#: `pre-commit run <id> ... --all-files` runs the real formatter over the whole tree; the plain
#: pre-push run (the hooks over the change's own diff) is taken as passing.
PRE_COMMIT = f"""\
#!/bin/sh
echo "skip=[$SKIP] $*" >> "$LOG/precommit"
case "$2" in
  ruff-format)
    if {BIN}/ruff format --check . >"$LOG/ruff" 2>&1; then
      echo 'ruff format --check.....Passed'
    else
      echo 'ruff format --check.....Failed'; cat "$LOG/ruff"; exit 1
    fi;;
  *) echo 'lint over the diff.....Passed';;
esac
"""


@pytest.fixture
def log(tmp_path, monkeypatch):
    bin_dir, log = tmp_path / "bin", tmp_path / "log"
    bin_dir.mkdir()
    log.mkdir()
    f = bin_dir / "pre-commit"
    f.write_text(PRE_COMMIT)
    f.chmod(f.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("LOG", str(log))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv(A.IN_GATE_ENV, raising=False)
    return log


def _write(repo: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fixture")


@pytest.fixture
def project(repo, log):
    run_cli(repo, "init")
    _write(
        repo,
        {
            ".pre-commit-config.yaml": HOOKS,
            ".gitignore": "__pycache__/\n",
            "pkg/__init__.py": "",
            "pkg/mod.py": "A = 1\n",
            "pkg/other.py": "B = 1\n",
            "tests/test_mod.py": "from pkg import mod\n\n\ndef test_a():\n    assert mod.A\n",
            SIZE: SIZE_GUARD,
            LITERALS: LITERAL_GUARD,
        },
    )
    return repo


def _branch(repo: Path, files: dict[str, str]) -> None:
    _git(repo, "switch", "-q", "-c", "work")
    _write(repo, files)


def _ci(repo: Path, **ci):
    cfg = Config.load(repo)
    for key, value in ci.items():
        setattr(cfg.ci, key, value)
    return CI.run(repo, cfg, base="main", for_item=True)


BAD = {
    "size": ({"pkg/big.py": "# long\n" * 80}, SIZE),
    "literal": ({"pkg/new.py": 'WHO = "some-agent"\n'}, LITERALS),
}


# ---- the acceptance fixture -----------------------------------------------------------------


def test_a_clean_branch_passes_and_the_cost_is_counted_in_files_and_tests(project):
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    res = _ci(project)
    assert res.ok, res.output
    assert res.scope["tree_guards"]["files"] == 2 and res.scope["tree_guards"]["tests"] == 2
    assert res.scope["ran"]["tree-tests"] is True and res.scope["ran"]["tree-command"] is True
    assert not {SIZE, LITERALS} & set(res.scope["always_tests"]), "run once, in their own stage"


@pytest.mark.parametrize("kind", sorted(BAD))
def test_a_branch_that_breaks_a_whole_tree_guard_fails_the_tier(project, kind):
    files, guard = BAD[kind]
    _branch(project, files)
    res = _ci(project)
    assert res.status == "failed"
    assert [i.split("::")[0] for i in res.failures["failed_tests"]] == [guard]
    assert res.scope["ran"]["tree-tests"] is False


def test_an_unformatted_file_fails_the_tier_as_a_blocking_check(project):
    _branch(project, {"pkg/mod.py": "A   =  2\n"})
    res = _ci(project)
    assert res.status == "failed" and res.scope["ran"]["tree-command"] is False
    assert res.scope["ran"]["tree-tests"] is True, "the next check still says what it found"
    assert not BL.only_tests_failed(res.checks), [c.id for c in res.checks]


def test_a_skip_in_the_callers_environment_does_not_skip_the_lint(project, log, monkeypatch):
    """pre-commit exits 0 for a hook named in SKIP: a pass over nothing."""
    monkeypatch.setenv("SKIP", "ruff-format")
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    assert _ci(project).ok
    seen = (log / "precommit").read_text().splitlines()
    assert [s for s in seen if "run ruff-format" in s] == [
        "skip=[] run ruff-format --hook-stage pre-push --all-files"
    ]


def test_the_merged_tree_is_judged_not_the_branch_alone(project):
    """Each side is under the cap; only main plus branch is over it."""
    half = "# long\n" * 40
    _write(project, {"pkg/grow.py": f"{half}\n\nX = 1\nY = 2\n"})
    _git(project, "switch", "-q", "-c", "work")
    _write(project, {"pkg/grow.py": f"{half}\n\nX = 1\nY = 2\n" + "# more\n" * 10})
    _git(project, "switch", "-q", "main")
    _write(project, {SIZE: SIZE_GUARD.replace("> 400", "> 350")})
    _git(project, "switch", "-q", "work")
    res = _ci(project)
    assert res.status == "failed" and res.scope["ran"]["tree-tests"] is False


# ---- what could not run is never a pass -----------------------------------------------------


def _dark(monkeypatch, word: str) -> None:
    real = CommandRunner.run

    def run(self, declared, **kw):
        if word in str(declared):
            return CommandRun("unavailable", str(declared), TIMEOUT, "timed out after 60s")
        return real(self, declared, **kw)

    monkeypatch.setattr(CommandRunner, "run", run)


def test_guards_that_time_out_make_the_run_unavailable(project, monkeypatch):
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    _dark(monkeypatch, SIZE)
    res = _ci(project)
    assert res.status == "unavailable" and "timed out" in res.reason
    assert res.scope["ran"]["tree-tests"] == "unavailable"


def test_a_check_that_cannot_be_built_is_unavailable_and_the_others_still_run(project):
    _branch(project, {"pkg/mod.py": "A = 2\n", "tests/guard_test.go": "package x\n"})
    res = _ci(project, tree_guards=[SIZE, "tests/*_test.go"])
    assert res.status == "unavailable"
    assert "[ci].tree_guards_command" in res.reason, res.reason
    assert res.scope["ran"]["tree-command"] is True


def test_guards_that_only_collected_are_unavailable(project):
    """`--collect-only` exits 0 over tests that never ran."""
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    hooks = (project / ".pre-commit-config.yaml").read_text()
    _write(
        project, {".pre-commit-config.yaml": hooks.replace("tests/ -q", "tests/ -q --collect-only")}
    )
    res = _ci(project, tree_guards=[SIZE], tree_guards_command="")
    assert res.status == "unavailable" and res.scope["ran"]["tree-tests"] == "unavailable", (
        res.reason
    )


def test_guards_that_ran_no_test_are_unavailable(project):
    """Exit 0 over nothing executed verifies nothing."""
    skipped = "import pytest\n\n\n@pytest.mark.skip\ndef test_a():\n    pass\n"
    _branch(project, {"pkg/mod.py": "A = 2\n", SIZE: skipped})
    res = _ci(project, tree_guards=[SIZE], tree_guards_command="")
    assert res.status == "unavailable", res.reason
    assert "no test" in res.reason


def _settle(repo, res, monkeypatch, red_on_base):
    ids = res.failures["failed_tests"]
    found = {
        "red": set(ids) <= set(red_on_base),
        "still_failing": list(red_on_base),
        "base": "main",
        "base_sha": "a" * 40,
    }
    monkeypatch.setattr(GB, "_ci_ids", lambda *a: ids)
    monkeypatch.setattr(GB, "_unit_tests_def", lambda *a: NS(command="pytest"))
    monkeypatch.setattr(GB, "_linked", lambda *a: "B1")
    monkeypatch.setattr(BR, "on_base", lambda *a: found)
    monkeypatch.setattr(BL, "auto_decision", lambda *a: {})
    ev = {"ci_scope": res.scope, **res.failures}
    it, gdef = NS(id="T1", base="main"), NS(command="ddflow ci run")
    return GB.apply(repo, Config.load(repo), "a", it, "ci", gdef, res.status, ev, None, False)


RED = {"tests/test_mod.py": "def test_a():\n    raise AssertionError\n"}


def test_a_baseline_red_selection_is_not_accepted_over_guards_that_never_answered(
    project, monkeypatch
):
    _branch(project, RED)
    _dark(monkeypatch, SIZE)
    res = _ci(project)
    assert res.status == "failed" and res.scope["ran"]["tree-tests"] == "unavailable"
    outcome, why = _settle(project, res, monkeypatch, ["tests/test_mod.py::test_a"])
    assert outcome == "failed" and "tree-tests" in why, why


def test_a_baseline_red_selection_is_not_accepted_over_a_failed_tree_command(project, monkeypatch):
    _branch(project, {**RED, "pkg/mod.py": "A   =  2\n"})
    res = _ci(project)
    outcome, why = _settle(project, res, monkeypatch, ["tests/test_mod.py::test_a"])
    assert outcome == "failed" and "tree-command" in why, why


def test_a_baseline_red_selection_concludes_once_the_tree_guards_pass(project, monkeypatch):
    _branch(project, RED)
    res = _ci(project)
    outcome, why = _settle(project, res, monkeypatch, ["tests/test_mod.py::test_a"])
    assert outcome == "partial", why


# ---- the set is data ------------------------------------------------------------------------


def test_the_default_command_is_the_projects_own_lint_hooks_over_every_file(project):
    (command, tests) = TG.checks(Config(), project, SUITE)
    assert command.command == "SKIP= pre-commit run ruff-format --hook-stage pre-push --all-files"
    assert set(tests.files) == {SIZE, LITERALS}


def test_a_project_without_a_lint_hook_gets_no_lint_from_the_default(project):
    _write(project, {".pre-commit-config.yaml": HOOKS.replace("ruff", "other")})
    assert [c.id for c in TG.checks(Config(), project, SUITE)] == ["tree-tests"]


def test_a_lint_hook_of_another_stage_is_not_run_at_pre_push(project):
    manual = HOOKS.replace("types_or: [python]", "stages: [manual]")
    _write(project, {".pre-commit-config.yaml": manual})
    assert [c.id for c in TG.checks(Config(), project, SUITE)] == ["tree-tests"]


def test_another_stack_supplies_its_own_guard_command(project):
    cfg = Config()
    cfg.ci.tree_guards, cfg.ci.tree_guards_command = [], "go vet ./... && go test ./internal/arch"
    (only,) = TG.checks(cfg, project, SUITE)
    assert (only.id, only.command) == ("tree-command", cfg.ci.tree_guards_command)
    cfg.ci.tree_guards_command = ""
    assert TG.checks(cfg, project, SUITE) == [], "both empty: the tier is off"


@pytest.mark.parametrize("ok", [True, False])
def test_a_command_of_the_projects_own_runs_in_a_whole_suite_run_too(project, ok):
    """The suite holds the guard tests and the lint hooks, never this command: left out of a full
    run it would run in no ci of a project whose every run is full."""
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    command = "true" if ok else "echo the tree is wrong; false"
    res = _ci(project, command="echo suite", tree_guards_command=command)
    assert res.status == ("passed" if ok else "failed"), res.output
    assert res.scope["scope"] == "full" and res.scope["ran"]["tree-command"] is ok
    assert "suite" in res.output and "tree-command" in res.scope["tree_guards"]["checks"]


def test_a_whole_suite_run_records_which_guards_it_held(project):
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    checks = TG.checks(Config(), project, CS.tests_entry(project))
    held = TG.digest([c for c in checks if c.held])
    assert [c.id for c in checks if c.held] == ["tree-command"], "only the lint hooks are held"
    assert CS.plan(
        Config(), project, "main", requested="full",
        tree_checks=TG.checks(Config(), project, CS.tests_entry(project)),
    ).evidence()["holds"] == held  # fmt: skip
    assert "holds" not in _ci(project, command="true").scope


def test_a_selection_escalated_to_the_whole_suite_holds_no_lint(project, monkeypatch):
    """Escalated from a selected run, the pre-push hooks still see only the diff, not every file."""
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    monkeypatch.setattr(CS, "changed_files", lambda tree, base: ["pyproject.toml"])
    cfg = Config()
    cfg.ci.full_suite_interval_s = 0  # no deferral: the selection escalates to the whole suite
    checks = TG.checks(cfg, project, CS.tests_entry(project))
    plan = CS.plan(cfg, project, "main", requested="selected", tree_checks=checks)
    assert plan.scope == "full" and "holds" not in plan.evidence()
    assert [c.id for c in plan.tree_checks] == ["tree-command", "tree-tests"]


def test_under_an_explicit_ci_command_the_guard_tests_run_after_it(project):
    """That command may be anything, so it holds no guard: they run after it, and fail the run."""
    _branch(project, BAD["size"][0])
    res = _ci(project, command="echo suite")
    assert res.scope["scope"] == "full" and res.scope["ran"]["tree-tests"] is False
    assert res.status == "failed" and "holds" not in res.scope


def test_a_suite_that_timed_out_is_unavailable_whatever_the_command_would_say(project):
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    cfg = Config.load(project)
    cfg.ci.command, cfg.ci.tree_guards_command = "sleep 30", "true"
    res = CI.run(project, cfg, base="main", for_item=True, timeout_s=1)
    assert res.status == "unavailable" and res.scope["ran"] == {}


@pytest.mark.parametrize("check", ["tree-command", "tree-pins"])
def test_a_failed_check_that_is_no_test_is_never_baseline_red(check):
    """Its failure is in no list of failing ids, whichever check the tier gains next."""
    scope = {"scope": "full", "ran": {check: False}, "tree_guards": {"checks": [check]}}
    said = GB._guards_unran("ci", {"ci_scope": scope})
    assert check in said and ("tree_guards_command" in said) == (check == "tree-command")


def test_a_stage_that_gave_no_answer_is_not_listed_as_a_failed_check(project, monkeypatch):
    _branch(project, RED)
    _dark(monkeypatch, SIZE)
    assert "tree-guard" not in " ".join(c.id for c in _ci(project).checks if not c.ok)


def test_a_tree_git_cannot_list_is_unavailable_not_a_tree_without_guards(project, monkeypatch):
    monkeypatch.setattr(TG.G, "paths", lambda *a, **k: None)
    cfg = Config()
    cfg.ci.tree_guards_command = ""
    (only,) = TG.checks(cfg, project, "pytest")
    assert only.problem and not only.command
    (said,) = TG.listing(cfg, project)
    assert TG.summary(cfg, project)["unknown"] is True
    assert "unknown" in said and "could not list" in said and "0 test file" not in said


def test_the_tree_is_listed_once_so_a_later_failure_cannot_empty_it(project, monkeypatch):
    real, calls = TG.G.paths, []

    def once(*args, **kw):
        calls.append(args)
        return real(*args, **kw) if len(calls) == 1 else None

    monkeypatch.setattr(TG.G, "paths", once)
    cfg = Config()
    cfg.ci.tree_guards_command = ""
    (only,) = TG.checks(cfg, project, SUITE)
    assert only.files == (LITERALS, SIZE) and len(calls) == 1


def test_a_check_with_no_answer_decides_over_a_later_one_that_passed(project):
    """Whatever order the tier lists them in: the next check may come after the unanswered one."""
    unbuilt = TG.Check("tree-pins", "the pins", problem="no recipe could be read")
    passing = TG.Check("tree-command", "the command", "true")
    scope, last, _out = RS.run_tree_checks(Config.load(project), project, [unbuilt, passing], 60)
    assert scope.ok == {"tree-pins": False, "tree-command": True} and scope.unran == {"tree-pins"}
    assert not last.ran and "no recipe" in last.reason


def test_a_guard_run_that_crashed_after_a_known_failure_gave_no_answer(project):
    """It printed one failure and stopped: what it never reached is unknown, so even alone it is
    no verdict (at merge the one failure could be the base's, and the rest unseen)."""
    crash = "sh -c 'echo \"FAILED tests/x.py::t - red on main\"; echo INTERNALERROR; exit 3'"
    check = TG.Check("tree-tests", "tree-guard tests", crash, ("tests/x.py",), tests=True)
    scope, _last, _out = RS.run_tree_checks(Config.load(project), project, [check], 60)
    assert scope.unran == {"tree-tests"}


@pytest.mark.parametrize(
    "suite",
    [
        "pytest tests/ -q",
        "python -m pytest tests/ -q",
        "pytest tests/ -m pytest",
        "pytest tests/ -q -k'not test_no_file_is_over_the_cap'",
        "pytest tests/ -q --maxfail=1",
    ],
)
def test_no_whole_suite_is_taken_to_have_run_the_guard_tests(project, suite):
    """Selection, fail-fast and test paths decide what a suite really runs; its command line cannot
    prove a guard ran, so the guard tests always run as their own stage."""
    cfg = Config()
    cfg.ci.tree_guards, cfg.ci.tree_guards_command = [SIZE], ""
    assert not TG.checks(cfg, project, suite)[0].held


def test_the_guards_run_with_the_suites_own_selection_off(project):
    """A marker, keyword or deselected id of the suite must not leave a guard out."""
    cfg = Config()
    cfg.ci.tree_guards, cfg.ci.tree_guards_command = [SIZE, LITERALS], ""
    suite = "pytest tests/ -q -k 'not literal' -m fast --deselect tests/test_arch_literals.py"
    (tests,) = TG.checks(cfg, project, suite)
    assert "--deselect" not in tests.command and tests.command.endswith("-m '' -k ''"), (
        tests.command
    )


def test_guards_that_collected_nothing_make_the_run_unavailable(project):
    """pytest exits 5 for an empty guard file: no verdict, so the run is no failure either."""
    _branch(project, {"pkg/mod.py": "A = 2\n", SIZE: "# nothing here\n"})
    res = _ci(project, tree_guards=[SIZE], tree_guards_command="")
    assert res.status == "unavailable", (res.status, res.reason)


def test_a_fail_fast_suite_is_lifted_for_the_guards(project):
    """With -x a guard red on main would hide every guard after it."""
    cfg = Config()
    cfg.ci.tree_guards, cfg.ci.tree_guards_command = [SIZE, LITERALS], ""
    (tests,) = TG.checks(cfg, project, "pytest tests/ -x -q")
    assert "--maxfail=0" in tests.command and not tests.problem, tests.command


def test_a_collect_only_suite_runs_no_guard(project):
    cfg = Config()
    cfg.ci.tree_guards, cfg.ci.tree_guards_command = [SIZE], ""
    assert "collect" in TG.checks(cfg, project, "pytest tests/ --collect-only -q")[0].problem


def test_a_whole_suite_run_claims_no_guard_while_the_caller_skips_hooks(project, monkeypatch):
    """pre-commit takes SKIP from the environment: the suite may have run without the lint."""
    monkeypatch.setenv("SKIP", "ruff-format")
    checks = TG.checks(Config(), project, CS.tests_entry(project))
    plan = CS.plan(Config(), project, "main", requested="full", tree_checks=checks)
    assert "holds" not in plan.evidence() and plan.tree_checks == checks


def test_the_checks_alone_say_nothing_of_hooks_they_never_had(project):
    failing = [TG.Check("tree-command", "tree-guard command", "false")]
    scope, _last, _out = RS.run_tree_checks(Config.load(project), project, failing, 60)
    assert "tree-guard command failed" in scope.why and "hooks" not in scope.why


def test_no_declared_guard_adds_no_stage_and_no_evidence(project):
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    res = _ci(project, tree_guards=[], tree_guards_command="")
    assert res.ok and "tree_guards" not in res.scope
    assert set(res.scope["ran"]) <= {"hooks", "selected", "always"}


def test_list_guards_names_the_set_its_commands_and_the_globs_that_match_nothing(
    project, monkeypatch
):
    cfg = Config()
    cfg.ci.tree_guards = [SIZE, "tests/test_gone.py"]
    lines = "\n".join(GD.listing(GD.tier(cfg, project)) + TG.listing(cfg, project))
    assert "tree guards: 1 test file(s)" in lines and SIZE in lines
    assert "pre-commit run ruff-format" in lines
    assert "matches no file: tests/test_gone.py" in lines
    calls = []
    real = TG.G.paths
    monkeypatch.setattr(TG.G, "paths", lambda *a, **k: calls.append(a) or real(*a, **k))
    from ddflow.api import ci as API_CI

    API_CI.guards(project, where=project)
    assert len(calls) == 1, "one listing serves the tier and the summary"
    code, out, _ = run_cli(project, "ci", "run", "--list-guards")
    assert code == 0 and "tree guards: 2 test file(s)" in out


# ---- this repository ------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[1]
WHOLE_TREE = (
    "arch_deps",
    "file_size_ratchet",
    "module_splits",
    "architecture_guards",
    "repo_is_generic",
    "parity_gate",
    "event_upcasters",
    "ports_contract",
    "evidence_reader_parity",
    "config_layout",
    "numeric_knob_ratchet",
    "arch_interfaces",
    "no_agent_literals",
    "ratchet_no_dead_knobs",
)


def test_auto_names_the_shipped_set_and_a_project_adds_to_it(project):
    _write(project, {"tests/test_mine.py": "def test_m():\n    pass\n"})
    cfg = Config()
    assert cfg.ci.tree_guards == [TG.AUTO]
    cfg.ci.tree_guards = [TG.AUTO, "tests/test_mine.py", "tests/test_gone.py"]
    assert TG.files(cfg, project) == [LITERALS, SIZE, "tests/test_mine.py"]
    assert TG.unmatched(cfg, project) == ["tests/test_gone.py"], "a shipped glob is no claim"
    assert TG.declared(cfg, ["tests/test_mine.py"]) and TG.declared(Config(), [SIZE])


def test_the_default_set_holds_every_whole_tree_guard_of_this_repository():
    found = set(TG.files(Config(), ROOT))
    assert {f"tests/test_{n}.py" for n in WHOLE_TREE} <= found
    held = [p for p in TG._matching(Config(), ROOT).items() if not p[1]]
    assert held == [], "a guard was renamed: fix TG.SHIPPED"


def test_a_tree_guard_is_not_reported_as_left_out_of_the_guard_tier():
    got = GD.tier(Config(), ROOT, repo=ROOT)
    assert not set(TG.files(Config(), ROOT)) & {p for p, _ in got.left_out}
