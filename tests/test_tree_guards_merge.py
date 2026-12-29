"""`ddflow merge` runs the tree-guards tier on the tree that would land (MR-tree-guards-tier).

A branch's ci judged main as it was then; another item may have landed since. `[merge].tree_guards`
runs the same checks on main plus the branch before git lands it, unless a recorded run already
judged that tree. A failure main has too, with the same text, does not count against the item."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import run_cli
from helpers import git as _git
from test_tree_guards import BAD, BIN, SIZE, SIZE_GUARD, _write, log, project  # noqa: F401

from ddflow import api
from ddflow.api.lifecycle import merge_tree_guards as MTG
from ddflow.api.lifecycle import merge_turn as MT
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.ci import tree_guards as TG
from ddflow.services.ci import tree_judge as TJ
from ddflow.services.cmdrunner import TIMEOUT, CommandRun, CommandRunner


@pytest.fixture(autouse=True)
def _outside_xdist(monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)


def _claimed(repo: Path, mode: str, files: dict[str, str]) -> Path:
    """T1 claimed and committed with ``files``, under `[merge].tree_guards` = ``mode``."""
    if mode != "warn":
        code, _o, err = run_cli(repo, "config", "merge.tree_guards", mode)
        assert code == 0, err
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "cfg", "--allow-empty")
    run_cli(repo, "task", "add", "T1", "--title", "edit", "--globs", "pkg/**")
    code, out, err = run_cli(repo, "--json", "claim", "T1", agent="bot")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    _write(tree, files)
    return tree


def _merge(repo: Path) -> tuple:
    said: list[str] = []
    before = _git(repo, "rev-parse", "main")
    out = api.merge_item(repo, "T1", agent="bot", on_progress=said.append)
    return out, "\n".join(said), before


def _record(repo: Path) -> dict:
    """The newest recorded outcome of the checks for T1 ({} for none)."""
    rows = [e for e in EventLog(repo).read_all() if e.data.get("gate") == MTG.GATE_ID]
    return {"kind": rows[-1].kind, **(rows[-1].data.get("evidence") or {})} if rows else {}


def test_the_knob_warns_by_default():
    assert Config().merge.tree_guards == "warn"


@pytest.mark.parametrize("kind", sorted(BAD))
def test_refuse_stops_a_branch_that_breaks_a_whole_tree_guard(project, kind):  # noqa: F811
    files, guard = BAD[kind]
    _claimed(project, "refuse", files)
    out, _said, before = _merge(project)
    assert out.exit == 3 and guard in out.reason, out.reason
    assert "nothing was merged" in out.reason and _git(project, "show", "main:pkg/mod.py")
    assert files.keys() - set(_git(project, "ls-files").splitlines()), before
    assert _record(project)["kind"] == "gate.failed"


def test_refuse_stops_an_unformatted_file(project):  # noqa: F811
    _claimed(project, "refuse", {"pkg/mod.py": "A   =  2\n"})
    out, _said, _before = _merge(project)
    assert out.exit == 3 and "tree-command" in out.reason, out.reason


def test_the_tree_that_would_land_is_judged_not_the_branch(project):  # noqa: F811
    """The branch alone is fine; main tightened the cap after it forked."""
    _claimed(project, "refuse", {"pkg/grow.py": "# long\n" * 50})
    _write(project, {SIZE: SIZE_GUARD.replace("> 400", "> 300")})
    out, _said, _before = _merge(project)
    assert out.exit == 3 and SIZE in out.reason, out.reason


def test_warn_lands_and_names_what_the_branch_broke(project):  # noqa: F811
    files, guard = BAD["size"]
    _claimed(project, "warn", files)
    out, said, _before = _merge(project)
    assert out.exit == 0, out.reason
    assert guard in said and "[merge].tree_guards" in said, said
    assert _record(project)["kind"] == "gate.failed"


def test_a_clean_branch_lands_with_the_checks_recorded(project):  # noqa: F811
    _claimed(project, "refuse", {"pkg/mod.py": "A = 2\n"})
    out, _said, _before = _merge(project)
    assert out.exit == 0, out.reason
    got = _record(project)
    assert got["kind"] == "gate.passed" and (got["files"], got["tests"]) == (2, 2), got
    assert got["checks"] == {"tree-command": "passed", "tree-tests": "passed"}


def test_off_runs_nothing(project, monkeypatch):  # noqa: F811
    _claimed(project, "off", BAD["size"][0])
    monkeypatch.setattr(TJ.RS, "run_tree_checks", lambda *a, **k: pytest.fail("it ran"))
    out, _said, _before = _merge(project)
    assert out.exit == 0 and _record(project) == {}


def _checked(repo: Path, tree: Path) -> None:
    """The checks run and recorded as `merge` does it, with nothing landed after them."""
    events = EventLog(repo)
    it = fold(events.read_all(), strict=False).items["T1"]
    head = _git(tree, "rev-parse", "HEAD")
    assert MTG._tree_guards(repo, Config.load(repo), events, it, "main", head, print)[0] is None


@pytest.mark.parametrize("fixed", [True, False], ids=["main fixed it", "main has it still"])
def test_a_pass_that_excused_mains_failure_counts_while_main_has_it(project, monkeypatch, fixed):  # noqa: F811
    """Main fixes the failure and the branch brings it back: the tree is the one judged before, the
    failure is now the branch's own (B-tree-guards-pass-reused-by-tree-alone)."""
    big = "pkg/main_big.py"
    _write(project, {big: "# long\n" * 80})
    tree = _claimed(project, "refuse", {"pkg/mod.py": "A = 2\n"})
    _checked(project, tree)
    seen = _record(project)
    assert seen["kind"] == "gate.passed" and seen["already_failing"], seen
    if not fixed:
        monkeypatch.setattr(TJ, "run_checks", lambda *a: pytest.fail("it ran again"))
        out, said, _before = _merge(project)
        assert out.exit == 0 and "by a recorded run" in said, out.reason
        return
    (project / big).unlink()
    _git(project, "add", "-A", "pkg")
    _git(project, "commit", "-qm", "main fixes it")
    _git(tree, "merge", "-q", "main", "-m", "sync")
    _write(tree, {big: "# long\n" * 80})
    out, said, _before = _merge(project)
    assert out.exit == 3 and SIZE in out.reason, (out.reason, said)


# ---- what main already fails ----------------------------------------------------------------


def test_a_failure_main_has_too_does_not_stop_the_item(project):  # noqa: F811
    _write(project, {"pkg/main_big.py": "# long\n" * 80})
    _claimed(project, "refuse", {"pkg/mod.py": "A = 2\n"})
    out, said, _before = _merge(project)
    assert out.exit == 0, out.reason
    assert "already" in said and SIZE in said, said


def test_a_new_offender_in_a_guard_main_fails_is_refused(project):  # noqa: F811
    _write(project, {"pkg/main_big.py": "# long\n" * 80})
    _claimed(project, "refuse", BAD["size"][0])
    out, _said, _before = _merge(project)
    assert out.exit == 3 and SIZE in out.reason, out.reason


# ---- no answer is no pass -------------------------------------------------------------------


def _no_answer(monkeypatch) -> None:
    real = CommandRunner.run

    def run(self, declared, **kw):
        if SIZE in str(declared):
            return CommandRun("unavailable", str(declared), TIMEOUT, "timed out after 60s")
        return real(self, declared, **kw)

    monkeypatch.setattr(CommandRunner, "run", run)


def test_checks_that_give_no_answer_refuse_under_refuse(project, monkeypatch):  # noqa: F811
    _claimed(project, "refuse", {"pkg/mod.py": "A = 2\n"})
    _no_answer(monkeypatch)
    out, _said, _before = _merge(project)
    assert out.exit == 3 and "timed out" in out.reason, out.reason
    assert _record(project)["kind"] == "gate.unavailable"


def test_checks_that_give_no_answer_are_said_under_warn(project, monkeypatch):  # noqa: F811
    _claimed(project, "warn", {"pkg/mod.py": "A = 2\n"})
    _no_answer(monkeypatch)
    out, said, _before = _merge(project)
    assert out.exit == 0 and "timed out" in said, said
    assert _record(project)["kind"] == "gate.unavailable"


def test_a_main_that_moved_during_the_run_is_not_what_was_judged(project, monkeypatch):  # noqa: F811
    _claimed(project, "refuse", {"pkg/mod.py": "A = 2\n"})
    real = TJ.RS.run_tree_checks

    def run(*args, **kw):
        if "pkg/late.py" not in _git(project, "ls-files").splitlines():
            _write(project, {"pkg/late.py": "L = 1\n"})
        return real(*args, **kw)

    monkeypatch.setattr(TJ.RS, "run_tree_checks", run)
    out, _said, _before = _merge(project)
    assert out.exit == 3 and "moved" in out.reason, out.reason


# ---- a run that judged the same tree stands -------------------------------------------------


def _ci_passed(repo: Path) -> None:
    code, out, err = run_cli(repo, "ci", "run", "--ref", "T1", agent="bot")
    assert code == 0, out + err


def test_a_ci_run_of_the_same_tree_is_not_repeated(project, monkeypatch):  # noqa: F811
    _claimed(project, "refuse", {"pkg/mod.py": "A = 2\n"})
    _ci_passed(project)
    monkeypatch.setattr(TJ.RS, "run_tree_checks", lambda *a, **k: pytest.fail("it ran again"))
    out, said, _before = _merge(project)
    assert out.exit == 0, out.reason
    assert "same tree" in said, said


def test_a_ci_run_of_an_older_main_is_repeated(project, monkeypatch):  # noqa: F811
    _claimed(project, "refuse", {"pkg/mod.py": "A = 2\n"})
    _ci_passed(project)
    _write(project, {"pkg/late.py": "L = 1\n"})
    real, ran = TJ.RS.run_tree_checks, []
    monkeypatch.setattr(TJ.RS, "run_tree_checks", lambda *a, **k: ran.append(1) or real(*a, **k))
    out, said, _before = _merge(project)
    assert out.exit == 0, out.reason
    assert ran and "same tree" not in said
    assert _record(project)["kind"] == "gate.passed"


# ---- what must not hide or cost anything ----------------------------------------------------


def test_a_suite_that_stops_at_its_first_failure_hides_nothing(project):  # noqa: F811
    """A guard main fails comes first; with `-x` the branch's own failure is never reached."""
    _write(project, {"pkg/main_lit.py": 'WHO = "some-agent"\n'})
    hooks = (project / ".pre-commit-config.yaml").read_text()
    _write(project, {".pre-commit-config.yaml": hooks.replace("tests/ -q", "tests/ -x -q")})
    _claimed(project, "refuse", BAD["size"][0])
    out, _said, _before = _merge(project)
    assert out.exit == 3 and SIZE in out.reason and "already" not in out.reason, out.reason


def test_a_project_that_declares_no_tier_pays_no_scratch_tree(project, monkeypatch):  # noqa: F811
    hooks = (project / ".pre-commit-config.yaml").read_text()
    _git(project, "rm", "-q", SIZE, "tests/test_arch_literals.py", ".pre-commit-config.yaml")
    _write(project, {"hooks.bak": hooks})
    _claimed(project, "refuse", {"pkg/mod.py": "A = 2\n"})
    monkeypatch.setattr(MTG, "merge_tree", lambda *a, **k: pytest.fail("a tree was made"))
    out, _said, _before = _merge(project)
    assert out.exit == 0 and _record(project) == {}, out.reason


def _ran(tree: str, scope: dict) -> SimpleNamespace:
    evidence = {"ci_scope": scope, "ci_run": {"tree": tree}}
    return SimpleNamespace(outcome="passed", evidence=evidence)


def test_a_whole_suite_pass_covers_only_the_checks_it_says_it_held():
    """The record says what the suite held when it ran. Read off the configuration at merge, a full
    run of `[ci].command = "true"` would cover the guards once the default is back."""
    held = [TG.Check(TG.COMMAND, "the command", "lint", held=True)]
    own = [TG.Check(TG.COMMAND, "the command", "make guards")]
    holds = {"scope": "full", "holds": TG.digest(held)}
    assert MTG._judged(_ran("t1", holds), held) == "t1"
    assert MTG._judged(_ran("t1", {"scope": "full"}), held) == "", "it held nothing it can name"
    assert MTG._judged(_ran("t1", holds), own) == ""
    said = {"ran": {TG.COMMAND: True}, "tree_guards": {"digest": TG.digest(own)}}
    assert MTG._judged(_ran("t1", {"scope": "full", **said}), own) == "t1"


@pytest.mark.parametrize("change", [{"command": "run b"}, {"files": ("b",)}])
def test_a_run_of_other_checks_on_the_same_tree_covers_nothing(change):
    """The same number of files under the same stage ids is not the same set."""
    then = [TG.Check(TG.TESTS, "t", "run a", ("a",), tests=True)]
    now = [replace(then[0], **change)]
    guards = {"files": 1, "digest": TG.digest(then)}
    scope = {"scope": "selected", "ran": {TG.TESTS: True}, "tree_guards": guards}
    assert MTG._judged(_ran("t1", scope), then) == "t1"
    assert MTG._judged(_ran("t1", scope), now) == ""


def test_the_merge_queues_landing_is_checked_when_main_moved_past_its_run(project):  # noqa: F811
    """Its suite judged main as it was when it started; the tier asks the recorded tree."""
    _claimed(project, "refuse", {"pkg/grow.py": "# long\n" * 50})
    _ci_passed(project)
    _write(project, {SIZE: SIZE_GUARD.replace("> 400", "> 300")})
    out = api.merge_item(project, "T1", agent="bot", rechecked=True)
    assert out.exit == 3 and SIZE in out.reason, out.reason


def _another_lands_first(repo: Path, monkeypatch, files: dict[str, str]) -> None:
    """While the merge waits for its turn, after its checks, another lane lands ``files``."""
    real, done = MT._commit_shards_before_merge, []

    def commit(*args):
        if not done:
            done.append(1)
            _write(repo, files)
        return real(*args)

    monkeypatch.setattr(MT, "_commit_shards_before_merge", commit)


TIGHTER = {SIZE: SIZE_GUARD.replace("> 400", "> 300")}


@pytest.mark.parametrize("recorded", [False, True], ids=["checked now", "covered by a ci run"])
def test_a_main_that_moved_before_the_landing_refuses_and_the_rerun_judges_it(
    project,  # noqa: F811
    monkeypatch,
    recorded,
):
    """The check ran on the main of before the wait; what lands is the branch on the newer one."""
    _claimed(project, "refuse", {"pkg/grow.py": "# long\n" * 50})
    if recorded:
        _ci_passed(project)
    _another_lands_first(project, monkeypatch, TIGHTER)
    out, _said, _before = _merge(project)
    assert out.exit == 3 and "main moved" in out.reason, out.reason
    assert "ddflow merge T1" in out.reason and "nothing was merged" in out.reason
    assert "pkg/grow.py" not in _git(project, "ls-tree", "-r", "--name-only", "main")
    again, _said, _before = _merge(project)
    assert again.exit == 3 and SIZE in again.reason, "the rerun judges the main there is now"


def test_a_main_that_moved_before_the_landing_is_said_under_warn(project, monkeypatch):  # noqa: F811
    _claimed(project, "warn", {"pkg/mod.py": "A = 2\n"})
    _another_lands_first(project, monkeypatch, {"pkg/landed.py": "B = 1\n"})
    out, said, _before = _merge(project)
    assert out.exit == 0, out.reason
    assert "main moved" in said and "[merge].tree_guards = warn" in said, said


@pytest.mark.parametrize("mode", ["off", "refuse"])
def test_a_main_that_moved_stops_nothing_where_nothing_was_checked(project, monkeypatch, mode):  # noqa: F811
    _claimed(project, mode, {"pkg/mod.py": "A = 2\n"})
    if mode == "refuse":  # a project that declares no such checks
        monkeypatch.setattr(MTG, "_may_have_checks", lambda *a: False)
    _another_lands_first(project, monkeypatch, {"pkg/landed.py": "B = 1\n"})
    out, said, _before = _merge(project)
    assert out.exit == 0 and "main moved" not in said, (out.reason, said)


def test_a_main_that_moved_only_in_the_event_log_is_the_same(project, monkeypatch):  # noqa: F811
    _claimed(project, "refuse", {"pkg/mod.py": "A = 2\n"})
    _another_lands_first(project, monkeypatch, {".ddflow/events/peer.jsonl": "{}\n"})
    out, _said, _before = _merge(project)
    assert out.exit == 0, out.reason


# ---- each answer weighs what it says --------------------------------------------------------


def test_a_failure_the_base_could_not_be_asked_about_is_no_pass(project, monkeypatch):  # noqa: F811
    _claimed(project, "refuse", BAD["size"][0])
    blind = lambda *a, **k: {"still_failing": [], "unmeasured": a[3]}  # noqa: E731
    monkeypatch.setattr(TJ.BR, "on_base", blind)
    out, _said, _before = _merge(project)
    assert out.exit == 3 and "could not be run on the base" in out.reason, out.reason
    assert _record(project)["kind"] == "gate.unavailable"


def _with_drift_on_main(repo: Path, files: dict[str, str]) -> tuple:
    _write(repo, {"pkg/main_drift.py": "M   =  1\n"})
    _claimed(repo, "refuse", files)
    return _merge(repo)


def test_lint_drift_main_has_too_does_not_stop_the_item(project):  # noqa: F811
    out, said, _before = _with_drift_on_main(project, {"pkg/mod.py": "A = 2\n"})
    assert out.exit == 0, out.reason
    assert "already" in said and "tree-command" in said, said


def test_new_lint_drift_beside_mains_is_refused(project):  # noqa: F811
    out, _said, _before = _with_drift_on_main(project, {"pkg/mod.py": "A   =  2\n"})
    assert out.exit == 3 and "tree-command" in out.reason, out.reason


def test_a_later_lint_hook_main_never_reached_is_not_waived_as_mains(project):  # noqa: F811
    """`a && b`: main fails a, so b never ran on either side; the same output says nothing of b."""
    _write(project, {"pkg/main_drift.py": "M   =  1\n"})
    cfg = Config.load(project)
    first = TG.Check(TG.COMMAND, "c", f"{BIN}/ruff format --check pkg/main_drift.py && false")
    found = TJ.Found()
    run = TJ.Run(project, cfg, _git(project, "rev-parse", "main"), None)
    _scope, _last, out = TJ.RS.run_tree_checks(cfg, project, [first], 60)
    TJ._command_failed(run, first, out, found)
    assert found.outcome == "failed" and not found.already


def test_merge_narrows_the_guards_from_the_same_command_ci_does(project, monkeypatch):  # noqa: F811
    """With no pre-commit `tests` hook, ci narrows from [ci].command; merge must too, or its
    checks differ from the ones ci recorded."""
    cfg = Config.load(project)
    cfg.ci.command = "pytest tests/ -q"
    monkeypatch.setattr(TJ.CS, "tests_entry", lambda tree: "")
    assert TJ.suite_command(project, cfg, project) == "pytest tests/ -q"


def test_behind_a_fail_fast_suite_a_failure_main_has_too_still_lands(project):  # noqa: F811
    """The guards run with the fail-fast lifted, so the whole list is known and is compared."""
    _write(project, {"pkg/main_big.py": "# long\n" * 80})
    hooks = (project / ".pre-commit-config.yaml").read_text()
    _write(project, {".pre-commit-config.yaml": hooks.replace("tests/ -q", "tests/ -x -q")})
    _claimed(project, "refuse", {"pkg/mod.py": "A = 2\n"})
    out, said, _before = _merge(project)
    assert out.exit == 0 and "already" in said, out.reason


def test_a_failure_whose_text_could_not_be_compared_is_no_pass(project, monkeypatch):  # noqa: F811
    """`still_failing` with `uncompared`: the base fails it too, but nothing shows it fails the same."""
    _claimed(project, "refuse", BAD["size"][0])
    same_id = lambda *a, **k: {"still_failing": a[3], "unmeasured": [], "uncompared": a[3]}  # noqa: E731
    monkeypatch.setattr(TJ.BR, "on_base", same_id)
    out, _said, _before = _merge(project)
    assert out.exit == 3 and "compared" in out.reason, out.reason
