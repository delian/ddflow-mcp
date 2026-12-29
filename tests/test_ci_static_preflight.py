"""The cheap static checks a ci run begins with (CI-static-preflight): a new failure ends the run,
one the base has stops nothing, and what passed is not run again."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_tree_guards import (  # noqa: F401 -- `project` is a fixture
    LITERALS,
    SIZE,
    SIZE_GUARD,
    _branch,
    _ci,
    _git,
    _write,
    project,
)

from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services import ci_scope as CS
from ddflow.services.ci import runner
from ddflow.services.ci import static_preflight as SP
from ddflow.services.ci import suite_scope as SS
from ddflow.services.ci import tree_guards as TG
from ddflow.services.ci import tree_judge as TJ
from ddflow.services.cmdrunner import CommandRunner

LONG = {"pkg/long.py": "# long\n" * 500}
OTHER = "tests/test_names.py"


@pytest.fixture(autouse=True)
def _outside_xdist(monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)


def _cfg(repo: Path, *globs: str) -> Config:
    cfg = Config.load(repo)
    cfg.ci = replace(cfg.ci, preflight=list(globs))
    return cfg


def _commit(repo: Path, files: dict[str, str]) -> str:
    _write(repo, files)
    return _git(repo, "rev-parse", "HEAD")


def _check(repo: Path, *globs: str, base: str) -> SP.Said:
    cfg = _cfg(repo, *(globs or (SIZE,)))
    return SP.check(repo, cfg, repo, sha=_git(repo, "rev-parse", "HEAD"), base=base)


def test_there_are_none_by_default(project, monkeypatch):  # noqa: F811
    monkeypatch.setattr(TJ, "run_checks", lambda *a: pytest.fail("something ran"))
    assert Config().ci.preflight == []
    assert SP.check(project, Config.load(project), project, sha="x", base="y") == SP.Said()


def test_a_clean_tree_goes_on_and_its_files_are_done(project):  # noqa: F811
    base = _git(project, "rev-parse", "HEAD")
    said = _check(project, base=base)
    assert (said.stop, said.lines, said.done) == ("", (), frozenset({SIZE}))
    assert said.evidence["outcome"] == "passed" and said.evidence["tests"]


def test_a_new_failure_ends_the_run_and_names_the_check(project):  # noqa: F811
    base = _git(project, "rev-parse", "HEAD")
    _commit(project, LONG)
    said = _check(project, base=base)
    assert SIZE in said.stop and "no other test ran" in said.stop, said
    assert said.done == frozenset()


def test_a_failure_of_the_base_is_named_and_stops_nothing(project):  # noqa: F811
    base = _commit(project, LONG)
    _commit(project, {"pkg/fine.py": "A = 1\n"})
    said = _check(project, base=base)
    assert said.stop == "" and SIZE in said.lines[0] and "already failing" in said.lines[0]
    assert len(said.lines) == 1, "it was compared, and nothing says it was not"
    assert said.done == frozenset(), "it runs again, so that the run records it as before"


def test_the_same_test_failing_for_another_reason_ends_the_run(project):  # noqa: F811
    base = _commit(project, LONG)
    _commit(project, {"pkg/longer.py": "# also\n" * 600, "pkg/long.py": "A = 1\n"})
    assert SIZE in _check(project, base=base).stop


@pytest.mark.parametrize("why", ["it does not import", "it holds no test", "the suite is unknown"])
def test_a_check_without_an_answer_is_said_and_stops_nothing(project, monkeypatch, why):  # noqa: F811
    base = _git(project, "rev-parse", "HEAD")
    if why == "the suite is unknown":
        monkeypatch.setattr(TJ, "suite_command", lambda *a: "")
    else:
        _commit(project, {SIZE: "import no_such_module\n" if "import" in why else "A = 1\n"})
    said = _check(project, base=base)
    assert said.stop == "" and said.done == frozenset()
    assert "no verdict" in said.lines[0], said


def test_a_name_that_matches_no_file_is_said(project, monkeypatch):  # noqa: F811
    monkeypatch.setattr(TJ, "run_checks", lambda *a: pytest.fail("something ran"))
    said = _check(project, "tests/test_gone_*.py", base="HEAD")
    assert said.stop == "" and "tests/test_gone_*.py" in said.lines[0]


# --- the later stages -------------------------------------------------------------------------------


def _planned(cfg: Config, tree: Path, suite: str) -> CS.Plan:
    """A plan whose three stages each hold the size guard and another file."""
    both = [SIZE, OTHER]
    checks = [TG.tests_check(cfg, tree, suite, both)]
    named = f"pytest -q {' '.join(both)}"
    return CS.Plan(
        "selected", "x", command=named, always_command=named, tests=list(both), always=list(both),
        tree_checks=checks, tree_digest=TG.digest(checks),
    )  # fmt: skip


def test_what_passed_is_in_no_later_stage(project):  # noqa: F811
    _commit(project, {OTHER: "def test_names(): pass\n"})
    cfg, suite = _cfg(project, SIZE), "pytest tests/ -q"
    scope = _planned(cfg, project, suite)
    digest, files = scope.tree_digest, scope.tree_checks[0].files
    SP.spare(cfg, project, scope, suite, frozenset({SIZE}))
    for command in (scope.command, scope.always_command, scope.tree_checks[0].command):
        assert SIZE not in command and OTHER in command
    # what the merge compares to know that ci checked this very tree is as planned: all passed
    assert (scope.tree_digest, scope.tree_checks[0].files) == (digest, files)
    assert scope.tests == scope.always == [SIZE, OTHER], "the record counts them as covered"


def test_a_stage_is_left_as_it_is_when_nothing_of_it_passed(project):  # noqa: F811
    _commit(project, {OTHER: "def test_names(): pass\n"})
    cfg, suite = _cfg(project, SIZE), "pytest tests/ -q"
    scope, before = _planned(cfg, project, suite), _planned(cfg, project, suite)
    SP.spare(cfg, project, scope, suite, frozenset())
    assert scope == before


def test_a_stage_of_which_all_passed_does_not_run_and_counts_as_passed(project):  # noqa: F811
    _commit(project, {OTHER: "def test_names(): pass\n"})
    cfg, suite = _cfg(project, SIZE), "pytest tests/ -q"
    scope = _planned(cfg, project, suite)
    digest, files = scope.tree_digest, scope.tree_checks[0].files
    SP.spare(cfg, project, scope, suite, frozenset({SIZE, OTHER}))
    assert (scope.command, scope.always_command, scope.tree_checks[0].command) == ("", "", "")
    assert scope.ok == {"selected": True, "always": True, TG.TESTS: True}
    assert (scope.tree_digest, scope.tree_checks[0].files) == (digest, files)


def test_a_whole_suite_run_has_no_stage_to_spare(project):  # noqa: F811
    SP.spare(_cfg(project, SIZE), project, None, "pytest", frozenset({SIZE}))


# --- through `ddflow ci run` -----------------------------------------------------------------------


RED = "def test_a():\n    raise AssertionError('a selected test ran')\n"


def _names(res) -> str:
    return res.reason + res.output


def test_an_over_long_file_ends_ci_before_any_selected_test(project):  # noqa: F811
    _branch(project, {**LONG, "tests/test_mod.py": RED})
    res = _ci(project, preflight=[SIZE])
    assert res.status == "failed" and SIZE in res.reason and "no other test ran" in res.reason
    assert "a selected test ran" not in _names(res)
    assert res.scope["preflight"]["outcome"] == "failed"
    late = _ci(project, preflight=[])
    assert "a selected test ran" in _names(late), "without them it ran, and said so afterwards"


def test_the_same_failure_on_the_base_does_not_stop_ci(project):  # noqa: F811
    _write(project, LONG)
    _branch(project, {"tests/test_mod.py": RED})
    res = _ci(project, preflight=[SIZE])
    assert "a selected test ran" in _names(res)
    assert "already failing on the base" in res.scope["why"] and SIZE in res.scope["why"]


def test_a_clean_run_runs_each_file_once(project):  # noqa: F811
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    plain, first = _ci(project, preflight=[]), _ci(project, preflight=[SIZE])
    assert plain.ok and first.ok, first.output
    assert SIZE in plain.output and SIZE not in first.output.replace("[ci].preflight", "")
    assert first.scope["tree_guards"]["digest"] == plain.scope["tree_guards"]["digest"]


def test_guards_that_are_all_first_checks_run_once(project):  # noqa: F811
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    plain = _ci(project, preflight=[])
    first = _ci(project, preflight=[SIZE, LITERALS])
    assert first.ok, first.output
    assert first.scope["ran"][TG.TESTS] is True and SIZE not in first.output
    assert first.scope["tree_guards"]["digest"] == plain.scope["tree_guards"]["digest"]


def _clock(monkeypatch, by: float) -> list:
    """The time given to each command, where every command takes ``by`` seconds."""
    real, asked, now = CommandRunner.run, [], [0.0]

    def run(self, command, **kw):
        asked.append(kw["timeout_s"])
        now[0] += by
        return replace(real(self, command, **kw), elapsed_s=by)

    fake = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(SP, "CLOCK", fake)
    monkeypatch.setattr(TJ, "CLOCK", fake)
    monkeypatch.setattr(CommandRunner, "run", run)
    return asked


def test_they_run_within_the_time_of_this_run_and_it_pays_for_them(project, monkeypatch):  # noqa: F811
    """`ddflow ci run --timeout N`: N for all of it, not the configured time for them besides."""
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    asked = _clock(monkeypatch, 100.0)
    cfg = Config.load(project)
    cfg.ci.preflight = [SIZE]
    res = CI.run(project, cfg, base="main", for_item=True, timeout_s=900)
    assert res.ok, res.output
    assert asked[:3] == [900, 800, 700] and res.scope["preflight_s"] == 100.0


ALONE = "tests/test_alone.py"


@pytest.mark.parametrize(
    ("text", "status"),
    [("import no_such_module\n", "unavailable"), ("def test_x(): assert False\n", "failed")],
    ids=["no answer", "red on the base too"],
)
@pytest.mark.parametrize("full", [False, True], ids=["selected", "whole suite"])
def test_a_first_check_without_a_pass_is_in_the_verdict(project, monkeypatch, text, status, full):  # noqa: F811
    """A file no other stage holds: the others run, and the run is no pass."""
    _write(project, {ALONE: text})
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    if full:  # the suite's own command, green: it may leave the file out
        monkeypatch.setattr(runner, "_needs_suite_slot", lambda *a, **k: False)
        monkeypatch.setattr(runner, "resolve_command", lambda *a: ("true", ""))
    cfg = Config.load(project)
    cfg.ci.preflight = [ALONE]
    cfg.ci.tree_guards = [SIZE]
    res = CI.run(project, cfg, base="main", for_item=not full, full=full)
    assert res.status == status, (res.status, res.reason, res.output)
    assert ALONE in res.scope["why"] + res.output + res.reason
    assert full or res.scope["ran"][TG.TESTS] is True, "the later stages ran"


def test_a_whole_suite_pays_for_them_too(project, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runner, "_needs_suite_slot", lambda *a, **k: False)
    monkeypatch.setattr(runner, "resolve_command", lambda *a: ("true", ""))
    asked = _clock(monkeypatch, 100.0)
    cfg = Config.load(project)
    cfg.ci.preflight = [SIZE]
    assert CI.run(project, cfg, base="main", full=True, timeout_s=900).ok
    assert asked == [900, 800]


def test_a_whole_suite_run_says_that_the_setting_names_no_file(project, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(runner, "_needs_suite_slot", lambda *a, **k: False)
    monkeypatch.setattr(runner, "resolve_command", lambda *a: ("true", ""))
    cfg = Config.load(project)
    cfg.ci.preflight = ["tests/test_gone_*.py"]
    assert CI.run(project, cfg, base="main", full=True).ok
    assert "tests/test_gone_*.py" in capsys.readouterr().err


def test_a_run_they_end_keeps_what_they_said_and_took(project, monkeypatch):  # noqa: F811
    _branch(project, LONG)
    asked = _clock(monkeypatch, 100.0)
    res = _ci(project, preflight=[SIZE])
    assert not res.ok and res.elapsed_s == 100.0 * len(asked), "what every command of theirs took"
    assert "assert not ['long.py']" in res.output and "long.py" in res.output_tail
    assert any(SIZE in i for i in res.failures["failed_tests"])


def test_what_they_took_is_in_the_time_of_a_run_that_goes_on(project, monkeypatch):  # noqa: F811
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    asked = _clock(monkeypatch, 100.0)
    res = _ci(project, preflight=[SIZE])
    assert res.ok and res.elapsed_s == 100.0 * len(asked)


@pytest.mark.parametrize(
    ("limit", "stop"), [(900, True), (150, False)], ids=["enough", "too little"]
)
def test_asking_the_base_is_within_the_time_too(project, monkeypatch, limit, stop):  # noqa: F811
    """What is left when the base is asked; and a base that had no time to answer proves nothing."""
    base = _git(project, "rev-parse", "HEAD")
    _commit(project, LONG)
    asked = _clock(monkeypatch, 100.0)
    real, gates = TJ.run_command_gate, []

    def gate(gdef, cwd, **kw):
        gates.append(gdef.timeout_s)
        if gdef.timeout_s < 100:
            return "unavailable", {"reason": "timed out"}
        return real(gdef, cwd, **kw)

    monkeypatch.setattr(TJ, "run_command_gate", gate)
    cfg = _cfg(project, SIZE)
    said = SP.check(project, cfg, project, sha="x", base=base, budget=limit)
    assert asked[0] == limit and gates and max(gates) <= limit - 100
    assert bool(said.stop) is stop and (stop or "no verdict" in said.lines[-1]), said


@pytest.mark.parametrize(
    "why",
    [
        "no gate to ask the base with",
        "not every failure is named",
        "its command cannot be narrowed",
        "it has no tree",
    ],
)
def test_a_failure_the_base_was_not_asked_about_does_not_end_the_run(project, monkeypatch, why):  # noqa: F811
    _commit(project, LONG)
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    if why == "no gate to ask the base with":
        real = TJ.G.load_gates
        without = lambda *a: {k: g for k, g in real(*a).items() if k != "unit_tests"}  # noqa: E731
        monkeypatch.setattr(TJ.G, "load_gates", without)
    elif why == "its command cannot be narrowed":
        monkeypatch.setattr(TJ.BR, "_probe", lambda *a: TJ.BR.NOT_PYTEST)
    elif why == "it has no tree":
        monkeypatch.setattr(TJ.BR, "_run_chunks", lambda *a: "no scratch worktree could be made")
    else:
        ids = TJ.failure_evidence
        monkeypatch.setattr(TJ, "failure_evidence", lambda *a: {**ids(*a), "failed_tests_more": 1})
    res = _ci(project, preflight=[SIZE])
    assert res.scope["scope"] != SP.STAGE and "no other test ran" not in res.reason, res
    assert "does not fail this way" not in res.reason
    assert res.status == "failed", "it is run again and counts"


def test_the_base_is_not_asked_when_the_time_is_over(project, monkeypatch):  # noqa: F811
    base = _git(project, "rev-parse", "HEAD")
    _commit(project, LONG)
    _clock(monkeypatch, 100.0)
    monkeypatch.setattr(TJ, "run_command_gate", lambda *a, **k: pytest.fail("the base was asked"))
    said = SP.check(project, _cfg(project, SIZE), project, sha="x", base=base, budget=100)
    assert said.stop == "" and "no verdict" in said.lines[-1], said


def test_no_check_starts_when_the_time_is_over(project, monkeypatch):  # noqa: F811
    asked = _clock(monkeypatch, 100.0)
    cfg = _cfg(project, SIZE)
    stage = SP._check_of(cfg, project, TJ.suite_command(project, cfg, project), [SIZE])
    one, two = replace(stage, id="one"), replace(stage, id="two")
    run = TJ.Run(project, cfg, "HEAD", None, 100.0)
    found = TJ.run_checks(run, [one, two], project, "", "", "x")
    assert len(asked) == 1 and found.outcome == TJ.UNAVAILABLE and "two" in found.why, found
    assert found.evidence["checks"] == {"one": TJ.PASSED, "two": TJ.UNAVAILABLE}


@pytest.mark.parametrize("first", [[], [SIZE]], ids=["no first checks", "first checks"])
def test_nothing_runs_where_the_run_may_not_be_uncontained(project, monkeypatch, first):  # noqa: F811
    _branch(project, LONG)
    refused = SS.ScopePlan("required", "", "no scope can be made here")
    monkeypatch.setattr(SS, "plan", lambda *a, **k: refused)
    monkeypatch.setattr(CommandRunner, "run", lambda *a, **k: pytest.fail("something ran"))
    res = _ci(project, preflight=first)
    assert (res.status, res.reason) == ("unavailable", "no scope can be made here"), res


def test_they_run_in_a_scope_of_the_run_that_is_stopped_after(project, monkeypatch):  # noqa: F811
    base = _git(project, "rev-parse", "HEAD")
    real, units, stopped = CommandRunner.run, [], []

    def run(self, command, **kw):
        units.append(kw.pop("suite_scope", ""))
        return real(self, command, **kw)

    plan = SimpleNamespace(
        refusal="",
        next_unit=lambda: "ddflow-ci-first",
        release=lambda name, control: stopped.append(name),
        evidence=lambda: {"scope": "ddflow-ci-first"},
    )
    monkeypatch.setattr(SS, "plan", lambda *a, **k: plan)
    monkeypatch.setattr(CommandRunner, "run", run)
    said = _check(project, base=base)
    assert units == stopped == ["ddflow-ci-first"]
    assert said.evidence["suite_scope"] == {"scope": "ddflow-ci-first"}


def test_a_run_with_every_test_file_spared_says_its_hooks_once(project):  # noqa: F811
    _branch(project, {"tests/test_alone.py": "def test_a():\n    assert True\n"})
    res = _ci(project, preflight=["tests/test_*.py"], tree_guards_command="")
    assert res.ok and res.scope["preflight_s"] and "python -m pytest" not in res.output, res
    said = [line for line in res.output.splitlines() if line.strip()]
    assert said and len(said) == len(set(said)), res.output
    assert [c.id for c in res.checks if "tests" in c.id], res.checks


@pytest.mark.parametrize("asked", ["the first time", "from the cache"])
def test_a_failing_test_the_base_lacks_does_not_end_the_run(project, asked):  # noqa: F811
    """The base neither passes nor fails it: that is no proof, whoever asked before."""
    base = _git(project, "rev-parse", "HEAD")
    text = (project / SIZE).read_text(encoding="utf-8")
    _commit(project, {SIZE: text + "\n\ndef test_added():\n    assert not 1\n"})
    if asked == "from the cache":
        _check(project, base=base)
    said = _check(project, base=base)
    assert said.stop == "" and said.again and "not shown to be new" in said.lines[-1], said


def test_a_pass_of_the_base_from_the_cache_is_shown_again(project):  # noqa: F811
    base = _git(project, "rev-parse", "HEAD")
    _commit(project, LONG)
    first, second = _check(project, base=base), _check(project, base=base)
    assert SIZE in first.stop and second.stop == first.stop


def test_a_pass_that_counts_too_few_tests_shows_nothing(project, monkeypatch):  # noqa: F811
    base = _git(project, "rev-parse", "HEAD")
    _commit(project, LONG)
    assert _check(project, base=base).stop, "the base's pass is in the cache now"
    said = ("passed", {"exit": 0, "summary": ["1 deselected in 0.01s"]})
    monkeypatch.setattr(TJ, "run_command_gate", lambda *a, **k: said)
    assert _check(project, base=base).stop == ""


def test_the_merge_does_not_run_the_base_a_second_time(project, monkeypatch):  # noqa: F811
    base = _git(project, "rev-parse", "HEAD")
    _commit(project, LONG)
    monkeypatch.setattr(TJ, "_passes_on_base", lambda *a: pytest.fail("the base ran again"))
    cfg = _cfg(project, SIZE)
    suite = TJ.suite_command(project, cfg, project)
    stage = SP._check_of(cfg, project, suite, [SIZE])
    found = TJ.run_checks(TJ.Run(project, cfg, base, None), [stage], project, suite, "", "x")
    assert found.outcome == TJ.FAILED and found.new == []


def test_no_tree_of_the_base_is_made_when_the_time_is_over(project, monkeypatch):  # noqa: F811
    base = _git(project, "rev-parse", "HEAD")
    _commit(project, LONG)
    asked = _clock(monkeypatch, 100.0)
    monkeypatch.setattr(TJ, "merge_tree", lambda *a: pytest.fail("a tree was made"))
    said = SP.check(project, _cfg(project, SIZE), project, sha="x", base=base, budget=200)
    assert asked[0] == 200 and max(asked[1:]) == 100, "the base was asked, within what was left"
    assert said.stop == "" and said.again, said


def test_a_run_whose_time_they_used_up_gets_no_more(project, monkeypatch):  # noqa: F811
    """The stages get what is left, not a floor of their own: a second, which ends without a verdict."""
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    asked = _clock(monkeypatch, 100.0)
    cfg = _cfg(project, SIZE)
    left = SP.Left(100)
    ended, _scope = SP.settle(project, cfg, project, "x", "main", "", None, None, left)
    assert ended is None and asked == [100] and left.seconds == 1
