"""Each `pre-commit run` of a full ci command is a step of its own: its own test report, its own
time (B-full-run-loses-its-test-times).

One shell command started pytest three times with one report file, so a full run that passed kept
the times of its last pytest only; and its 70 minutes were one figure.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.config import Config
from ddflow.services import durations as DU
from ddflow.services.ci import conditions as CD
from ddflow.services.ci import precommit as HS
from ddflow.services.ci import runner_stages
from ddflow.services.cmdrunner import CommandRun

FULL = (
    "pre-commit run --hook-stage pre-push --all-files && "
    "pre-commit run compat-slow --hook-stage manual --all-files && "
    "pre-commit run -c '/tmp/a b.yaml' scenarios-slow --hook-stage manual --all-files"
)


def test_the_full_command_is_taken_apart_into_its_named_steps():
    assert [s.name for s in HS._steps(FULL)] == ["hooks", "compat-slow", "scenarios-slow"]
    assert " && ".join(s.command for s in HS._steps(FULL)) == FULL


@pytest.mark.parametrize(
    "cmd",
    [
        "pytest tests && pytest tests/slow",
        "pre-commit run --all-files && make test",
        "pre-commit run --all-files; pre-commit run x --all-files",
        "pre-commit run --all-files && pre-commit run x --all-files | tee log",
        "pre-commit run --all-files && pre-commit run $(cat ids)",
        "(pre-commit run --all-files && pre-commit run x)",
        "X=1 pre-commit run --all-files",
    ],
)
def test_a_command_of_the_projects_own_stays_one_step_as_written(cmd):
    assert [(s.name, s.command) for s in HS._steps(cmd)] == [("hooks", cmd)]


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


@pytest.mark.parametrize(
    ("call", "name"),
    [
        ("pre-commit run lint --files 'src/$name.py'", "lint"),
        ("pre-commit run --from-ref main --to-ref HEAD", "hooks"),
        ("pre-commit run --files a.py b.py", "hooks"),
        ("pre-commit run --color never typecheck --all-files", "typecheck"),
    ],
)
def test_a_step_is_named_after_the_hook_it_runs_not_a_word_of_an_option(call, name):
    assert [s.name for s in HS._steps(f"{call} && pre-commit run last")] == [name, "last"]


def test_a_check_that_runs_in_two_steps_adds_up():
    def one(_step, _left):
        return CommandRun("ran", code=0, out="x....Passed\n- hook id: x\n- duration: 1.5s\n")

    _, seconds = HS._run_steps("pre-commit run x && pre-commit run x", 60, one)
    assert seconds == {"x": 3.0}


def test_the_seconds_of_each_check_are_read_and_passing_checks_say_no_more_than_before():
    told, seconds = HS._read_verbose(REPORT)
    assert seconds == {"ruff-check": 0.21, "tests": 1512.4, "broken": 3.0}
    assert "All checks passed!" not in told and "9 passed" not in told
    lines = [line for line in told.splitlines() if line.endswith(("Passed", "Failed", "Skipped"))]
    assert [line.split("...")[0] for line in lines] == [
        "ruff check (CI: Lint)", "tests (CI: tests)", "a check that is off", "broken",
    ]  # fmt: skip
    assert "- hook id: broken\n- exit code: 1\n\nwhat it said" in told, (
        "a failed check keeps its output"
    )


def test_a_check_the_config_makes_loud_is_told_whole(tmp_path):
    (tmp_path / ".pre-commit-config.yaml").write_text(
        "repos:\n  - repo: local\n    hooks:\n"
        "      - id: ruff-check\n        entry: ruff\n        verbose: true\n"
        "      - id: tests\n        entry: pytest\n        verbose: false\n"
    )
    loud = HS._loud_hook_ids(tmp_path)
    assert loud == {"ruff-check"} and not HS._loud_hook_ids(tmp_path / "none")
    told, seconds = HS._read_verbose(REPORT, loud)
    assert "- duration: 0.21s\n\nAll checks passed!" in told and "9 passed" not in told
    assert seconds["ruff-check"] == 0.21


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
    cmd = " && ".join(f"pre-commit run {h} --all-files".replace("  ", " ") for h in hooks)
    scope, record = SimpleNamespace(scope="full"), {}
    CD.bind(scope, record)
    with DU.capturing(tree, Config(), gate="ci") as cap:
        p, before, spent = runner_stages._execute(Config(), tree, cmd, scope, 120)
    return p, before, spent, record["conditions"], cap


def test_every_step_keeps_its_test_times_and_its_own_time(pre_commit):
    p, _, spent, conditions, cap = _run(pre_commit, "", "second")
    assert p.code == 0, p.output
    assert set(DU.load(pre_commit)["tests"]) == {"test_first.test_first", "test_second.test_second"}
    assert cap.status["reports_missing"] == 0
    assert list(conditions["stages"]) == ["hooks", "second"]
    walls = [stage["wall_s"] for stage in conditions["stages"].values()]
    assert all(walls) and abs(sum(walls) - spent) < 0.5
    assert conditions["check_seconds"] == {"first": 0.5, "second": 0.5}
    assert "first...." in p.output and "second...." in p.output


def test_a_step_that_fails_ends_the_run_and_every_steps_output_is_told(pre_commit):
    p, _, _, conditions, _ = _run(pre_commit, "", "third", "second")
    assert p.code == 1 and list(conditions["stages"]) == ["hooks", "third"]
    assert "first....Passed" in p.output and "third....Failed" in p.output
    assert "second" not in p.output
