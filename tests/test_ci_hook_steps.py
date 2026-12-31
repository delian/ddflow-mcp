"""Each `pre-commit run` of a full ci command is a step of its own: its own test report, its own
time (B-full-run-loses-its-test-times).

One shell command started pytest three times with one report file, so a full run that passed kept
the times of its last pytest only; and its 70 minutes were one figure.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.config import Config
from ddflow.services import durations as DU
from ddflow.services import workers as WK
from ddflow.services.ci import conditions as CD
from ddflow.services.ci import precommit as HS
from ddflow.services.ci import runner_stages, shell
from ddflow.services.cmdrunner import CommandRun

PRE_PUSH = "pre-commit run --hook-stage pre-push --all-files"
SLOW = "pre-commit run compat-slow --hook-stage manual --all-files"
FULL = f"{PRE_PUSH} && {SLOW} && pre-commit run e2e.x --hook-stage manual --all-files"
CONFIG = """\
repos:
  - repo: local
    hooks:
      - id: ruff-check
        entry: ruff
        verbose: true
      - id: tests
        entry: pytest
        verbose: false
        args: [-n, auto]
      - id: slow
        entry: pytest
        stages: [manual]
"""


def _names(command: str) -> list[str]:
    return [step.name for step in HS._steps(command)]


def test_the_full_command_is_taken_apart_into_its_named_steps():
    assert _names(FULL) == ["hooks", "compat-slow", "e2e.x"]
    assert " && ".join(step.command for step in HS._steps(FULL)) == FULL


def test_every_command_ddflow_writes_itself_is_known(tmp_path, monkeypatch):
    """As its own functions write it: a new shape there has to be known here."""
    (tmp_path / ".pre-commit-config.yaml").write_text(CONFIG)
    full = HS.with_slow_tier(tmp_path, Config(), HS.DEFAULT_COMMAND)
    assert _names(full) == ["hooks", "slow"]
    monkeypatch.setattr(shell.W, "rev", lambda *_: "a" * 40)
    scoped = shell.scope_to_diff(HS.DEFAULT_COMMAND, tmp_path, "main")
    assert "--from-ref" in scoped and _names(scoped) == ["hooks"]
    monkeypatch.setattr(WK, "compute", lambda *_a, **_k: WK.Workers(7, {}))
    with runner_stages.localize_hooks(
        tmp_path, Config(), full, {}, holding_suite=True
    ) as localized:
        assert _names(localized) == ["hooks", "slow"]


@pytest.mark.parametrize("path", ["/tmp/a.yaml", "/tmp/a b/c.yaml", "/tmp/it's/'q'.yaml"])
def test_the_copy_of_the_config_may_lie_anywhere(path):
    assert _names(FULL.replace("run ", f"run -c {shlex.quote(path)} ")) == _names(FULL)


@pytest.mark.parametrize(
    "cmd",
    [
        "pytest tests && pytest tests/slow",
        f"{PRE_PUSH} && make test",
        f"make lint && {PRE_PUSH}",
        f"{PRE_PUSH}; {SLOW}",
        f"{PRE_PUSH} && {SLOW} | tee log",
        f"{PRE_PUSH}  &&  {SLOW}",
        f"({PRE_PUSH} && {SLOW})",
        f"SKIP=x {PRE_PUSH}",
        "pre-commit run --all-files",
        "pre-commit run lint --files 'a && b.py'",
        "pre-commit run -c 'a' 'b' lint --hook-stage manual --all-files",
        "pre-commit run -c 'a''b' lint --hook-stage manual --all-files",
        "pre-commit run -c 'a && b.yaml' --hook-stage pre-push --all-files",
        "pre-commit run -c 'ab' lint --hook-stage manual --all-files",
        'pre-commit run -c "a lint --hook-stage manual --all-files',
        "pre-commit run -c a\\ lint --hook-stage manual --all-files",
    ],
)
def test_any_other_command_is_run_once_as_written(cmd):
    ran = []

    def one(step, left):
        ran.append((step.name, step.command, left))
        return CommandRun("ran", code=0, out="x....Passed\n- hook id: x\n- duration: 1s\n")

    got, seconds = HS._run_steps(cmd, 60, one)
    assert ran == [("hooks", cmd, 60)] and seconds == {}
    assert "- duration: 1s" in got.out, "told as it is"


def test_a_check_that_runs_in_two_steps_adds_up():
    def one(_step, _left):
        return CommandRun("ran", code=0, out="x....Passed\n- hook id: x\n- duration: 1.5s\n")

    _, seconds = HS._run_steps(f"{SLOW} && {SLOW}", 60, one)
    assert seconds == {"x": 3.0}


REPORT = """\
ruff check (CI: Lint)....................................................Passed
- hook id: ruff-check
- duration: 0.21s

All checks passed!

tests (CI: tests)........................................................Passed
- hook id: tests
- duration: 1512.4s

.... ruff said something..................................................Passed
9 passed
a check that is off.....................................................Skipped
- hook id: off
broken..................................................................Failed
- hook id: broken
- duration: 3s
- exit code: 1

what it said
"""


def test_the_seconds_of_each_check_are_read_and_passing_checks_say_no_more_than_before():
    told, seconds = HS._read_verbose(REPORT)
    assert seconds == {"ruff-check": 0.21, "tests": 1512.4, "broken": 3.0}
    assert "All checks passed!" not in told and "9 passed" not in told
    assert "hook id: ruff" not in told and "duration" not in told
    lines = [line for line in told.splitlines() if line.endswith(("Passed", "Failed", "Skipped"))]
    assert [line.split("...")[0] for line in lines] == [
        "ruff check (CI: Lint)", "tests (CI: tests)", "a check that is off", "broken",
    ]  # fmt: skip
    assert "- hook id: broken\n- exit code: 1\n\nwhat it said" in told, (
        "a failed check keeps its output"
    )


def test_a_check_the_config_makes_loud_is_told_whole(tmp_path):
    """Each call by the config it runs with: its own, or the one of the project."""
    (tmp_path / ".pre-commit-config.yaml").write_text(CONFIG)
    assert HS._loud_hook_ids(tmp_path / ".pre-commit-config.yaml") == {"ruff-check"}
    assert not HS._loud_hook_ids(tmp_path / "none")
    quiet = tmp_path / "it's another.yaml"
    quiet.write_text(CONFIG.replace("verbose: true", "verbose: false"))
    named = PRE_PUSH.replace("run ", f"run -c {shlex.quote(str(quiet))} ")
    whole = "- duration: 0.21s\n\nAll checks passed!"
    for command, loud in ((PRE_PUSH, 1), (named, 0), (f"{PRE_PUSH} && {named}", 1)):
        ran = lambda *_: CommandRun("ran", code=0, out=REPORT)  # noqa: E731
        got, seconds = HS._run_steps(command, 60, ran, tmp_path)
        assert got.out.count(whole) == loud and "9 passed" not in got.out
        assert seconds["ruff-check"] == pytest.approx(0.21 * len(command.split(" && ")))

    def rewrites(*_):
        (tmp_path / ".pre-commit-config.yaml").write_text(quiet.read_text())
        return CommandRun("ran", code=0, out=REPORT)

    assert whole in HS._run_steps(PRE_PUSH, 60, rewrites, tmp_path)[0].out, "as when it began"


@pytest.fixture
def pre_commit(tmp_path, monkeypatch):
    """A `pre-commit` that runs pytest on the named test file, as the hooks of a project do."""
    tree, bins = tmp_path / "tree", tmp_path / "bin"
    for folder in (tree, bins):
        folder.mkdir()
    for name in ("first", "second", "third"):
        (tree / f"test_{name}.py").write_text(f"def test_{name}(): assert {name != 'third'}\n")
    (tree / "pytest.ini").write_text("[pytest]\n")  # or a project around it names the tests
    script = bins / "pre-commit"
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "import pytest\n"
        "hook = next((a for a in sys.argv[2:] if a in ('second', 'third')), 'first')\n"
        "code = int(pytest.main(['-q', '-p', 'no:cacheprovider', f'test_{hook}.py']))\n"
        "print(f'{hook}....' + ('Failed' if code else 'Passed'))\n"
        "print(f'- hook id: {hook}\\n- duration: 0.5s')\n"
        "sys.exit(code)\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bins), prepend=":")
    return tree


def _run(tree: Path, *hooks: str):
    slow = [f"pre-commit run {h} --hook-stage manual --all-files" for h in hooks]
    cmd = " && ".join([PRE_PUSH, *slow])
    scope, record = SimpleNamespace(scope="full"), {}
    CD.bind(scope, record)
    with DU.capturing(tree, Config(), gate="ci") as cap:
        p, before, spent = runner_stages._execute(Config(), tree, cmd, scope, 120)
    return p, before, spent, record["conditions"], cap


def test_every_step_keeps_its_test_times_and_its_own_time(pre_commit):
    p, _, spent, conditions, cap = _run(pre_commit, "second")
    assert p.code == 0, p.output
    assert set(DU.load(pre_commit)["tests"]) == {"test_first.test_first", "test_second.test_second"}
    assert cap.status["reports_missing"] == 0
    assert list(conditions["stages"]) == ["hooks", "second"]
    walls = [stage["wall_s"] for stage in conditions["stages"].values()]
    assert all(walls) and abs(sum(walls) - spent) < 0.5
    assert conditions["check_seconds"] == {"first": 0.5, "second": 0.5}
    assert "first...." in p.output and "second...." in p.output


def test_a_step_that_fails_ends_the_run_and_every_steps_output_is_told(pre_commit):
    p, _, _, conditions, _ = _run(pre_commit, "third", "second")
    assert p.code == 1 and list(conditions["stages"]) == ["hooks", "third"]
    assert "first....Passed" in p.output and "third....Failed" in p.output
    assert "second" not in p.output
