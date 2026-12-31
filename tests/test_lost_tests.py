"""A test run whose worker crashed, or that counted fewer tests than it collected, is never a pass,
whatever its exit code (B748641defa); every run's record holds its numbers (B0bfa32c361)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import git, rpc_call
from test_ci_selected_scope import _branch, project, stubs  # noqa: F401 - fixtures

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import ci as CI
from ddflow.services import gates as G
from ddflow.services.ci import runner_stages as RS
from ddflow.services.cmdrunner import CommandRun
from ddflow.services.gates import status_notes as SN
from ddflow.services.testrunner import counts as TL
from ddflow.surfaces.declared.lifecycle_cli import merge_body
from ddflow.surfaces.mcp import Server

GOOD = "bringing up nodes...\n...s..                         [100%]\n5 passed, 1 skipped in 1.2s\n"
#: What pytest printed, with exit 0, when a worker broke on its last test.
CRASH = "....INTERNALERROR> def worker_internal_error(\nINTERNALERROR>  assert False\n"
LOST = f"{CRASH}{' ' * 73}[ 83%]\n5 passed, 1 warning in 1.44s\n"


@pytest.mark.parametrize(
    ("output", "numbers"),
    [
        (GOOD, {"counted": 6, "collected": 6}),
        ("..F.   [100%]\n1 failed, 3 passed in 1s\n", {"counted": 4, "collected": 4}),
        ("tests/a.py ....   [ 66%]\ntests/b.py ..   [100%]\n==== 6 passed in 1.0s ====\n",
         {"counted": 6, "collected": 6}),
        ("a.py::t PASSED   [ 50%]\na.py::u PASSED   [100%]\n2 passed in 1s\n",
         {"counted": 2, "collected": 2}),
        ("....   [4/4]\n4 passed in 1s\n", {"counted": 4, "collected": 4}),
        ("....   [4/6]\n4 passed in 1s\n", {"counted": 4, "collected": 6}),
        ("..   [ 99%]\n41999 passed in 9s\n", {"counted": 41999, "counted_percent": 99}),
        (GOOD + "\n$ pytest b\n....    [100%]\n4 passed in 1s\n", {"counted": 10, "collected": 10}),
        ("3 passed in 1s\n", {"counted": 3}),
        ("a.py .   [100%]\n==== 1 passed, 2 warnings in 0.01s ====\n", {"counted": 1, "collected": 1}),
        ("3 passed, 1 skipped\n", {}),  # pytest ends its summary with the time: a test's own print
        ("....   [ 66%]\n3 passed\n", {"counted_percent": 66}),
        ("1 passed, 2 deselected in 1s\n", {"counted": 1}),
        ("no tests ran in 0.01s\n", {}),
        ("....    [ 66%]\n", {"counted_percent": 66}),  # `-qq` prints no summary
        ("....    [100%]\n", {}),
        ("a.py::t PASSED [4/6]\n", {"counted": 4, "collected": 6}),
        ("a.py::t PASSED [6/6]\n", {"counted": 6, "collected": 6}),
        ("[ 50%] Building CXX object x.o\nok\n", {}),
        ("", {}),
    ],
)  # fmt: skip
def test_the_numbers_are_the_runners_own(output, numbers):
    assert TL.tally(output) == numbers


def test_what_a_run_lost_is_said():
    assert not TL.lost(TL.tally(GOOD)) and not TL.lost({}) and not TL.lost({"counted": 3})
    got = TL.tally(LOST)
    assert got == {"counted": 5, "counted_percent": 83, "internal_error": True}
    assert "internal error" in TL.lost(got) and "83%" in TL.lost(got)
    assert "4 of 6" in TL.lost(TL.tally("....   [4/6]\n4 passed in 1s\n"))
    one_run_lost = LOST + GOOD
    assert TL.lost(TL.tally(one_run_lost)), "a good run after it does not make up for it"
    assert TL.lost(TL.tally(GOOD + LOST))
    for short in ("....   [4/6]\n4 passed in 1s\n", "....   [ 66%]\n4 passed in 1s\n"):
        assert TL.lost(TL.tally(short + GOOD)) and TL.lost(TL.tally(GOOD + short))


@pytest.mark.parametrize(
    ("cut", "said"),
    [
        ("......   [ 60%]\n", "60%"),
        ("a.py::t PASSED [3/5]\n", "9 of 11"),
        (".....   [ 40%]\n......   [ 80%]\n", "80%"),
    ],
)
def test_a_run_cut_off_before_another_is_not_forgotten(cut, said):
    """It left no summary; progress that goes back shows that a new run began."""
    then = "...   [ 50%]\n...   [100%]\n6 passed in 1s\n"
    assert said in TL.lost(TL.tally(cut + then)), TL.tally(cut + then)
    assert not TL.lost(TL.tally("......   [100%]\n" + then)), "a whole one under `-qq`"
    assert not TL.lost(TL.tally(then)), "one run goes on"


def _gate(repo, output: str, code: int = 0):
    (repo / "said").write_text(output)
    gate = G.GateDef(id="unit_tests", command=f"cat said; exit {code}")
    return G.run_command_gate(gate, repo, cfg=Config.load(repo))


def test_a_gate_does_not_pass_on_exit_0_alone(repo):
    outcome, ev = _gate(repo, LOST)
    assert outcome == "unavailable" and "internal error" in ev["reason"] and ev["exit"] == 0
    outcome, ev = _gate(repo, "....   [ 66%]\n4 passed in 1s\n")
    assert outcome == "unavailable" and "66%" in ev["reason"]


def test_a_passed_and_a_failed_gate_keep_the_numbers(repo):
    outcome, ev = _gate(repo, GOOD)
    assert outcome == "passed" and ev["tests"] == {"counted": 6, "collected": 6}
    outcome, ev = _gate(repo, LOST, code=3)
    assert outcome == "failed" and ev["tests"]["internal_error"] is True
    outcome, ev = _gate(repo, "ok\n")
    assert outcome == "passed" and ev["tests"] == {"not_counted": True}, "said, not guessed"


@pytest.fixture
def broken_worker(repo, monkeypatch):
    """A project whose last test breaks its xdist worker, which pytest ends with exit 0
    (when the last test is all that is left: xdist has told the worker to end by then)."""
    for name in ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT"):
        monkeypatch.delenv(name, raising=False)  # of the run this test is in
    (repo / "conftest.py").write_text(
        "import pytest\n"
        "WORKER = []\n"
        "def pytest_configure(config): WORKER.extend([1] * hasattr(config, 'workerinput'))\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_runtest_logreport(report):\n"
        "    if WORKER and 'last' in report.nodeid and report.when == 'call':\n"
        "        raise RuntimeError('the worker breaks here')\n"
    )
    (repo / "test_x.py").write_text(
        "import time\ndef test_a(): pass\ndef test_b(): pass\ndef test_last(): time.sleep(0.5)\n"
    )
    return repo


def test_a_real_run_whose_worker_broke_is_no_pass(broken_worker):
    gate = G.GateDef(
        id="unit_tests", command="python -m pytest -q -n 1 -p no:cacheprovider test_x.py"
    )
    outcome, ev = G.run_command_gate(gate, broken_worker, cfg=Config.load(broken_worker))
    assert ev["exit"] == 0, ev
    assert outcome == "unavailable"
    assert ev["tests"] == {"counted": 2, "counted_percent": 66, "internal_error": True}


def _stage(output: str, code: int = 0):
    scope = SimpleNamespace(conditions={"stages": {"selected": {"wall_s": 1.0}}})
    got = RS._judged(scope, "selected", CommandRun("ran", code=code, out=output))
    return got, scope.conditions["stages"]["selected"]


def test_a_ci_stage_is_judged_and_recorded_the_same_way():
    """The scheduled full run and the check after a merge are runs of these stages too."""
    got, noted = _stage(LOST)
    assert not got.ran and "internal error" in got.reason and got.output == LOST
    assert noted["tests"]["counted"] == 5 and noted["wall_s"] == 1.0
    got, noted = _stage(GOOD)
    assert got.ran and got.code == 0 and noted["tests"] == {"counted": 6, "collected": 6}
    got, noted = _stage(LOST, code=3)
    assert got.ran and got.code == 3 and noted["tests"]["internal_error"] is True
    got, noted = _stage("ruff....Passed\n")
    assert got.ran and "tests" not in noted


# -- what cannot be counted


def _run(repo, command: str, output: str = "", gate: str = "unit_tests"):
    """The outcome of ``command`` as a gate; a `pytest` on the way prints ``output``, exit 0."""
    if output:
        (repo / "said").write_text(output)
        (repo / "pytest").write_text('#!/bin/sh\ncat "$(dirname "$0")/said"\n')
        (repo / "pytest").chmod(0o755)
    return G.run_command_gate(G.GateDef(id=gate, command=command), repo, cfg=Config.load(repo))


@pytest.mark.parametrize("command", ["make -s check", "go test ./..."])
def test_another_runners_pass_stands_and_says_it_was_not_counted(repo, command, monkeypatch):
    (repo / "go").write_text("#!/bin/sh\necho ok\n")
    (repo / "go").chmod(0o755)
    (repo / "Makefile").write_text("check:\n\t@echo ok\n")
    monkeypatch.setenv("PATH", str(repo), prepend=":")
    outcome, ev = _run(repo, command)
    assert outcome == "passed" and ev["tests"] == {"not_counted": True}


def test_pytest_that_shows_no_result_is_no_pass(repo):
    outcome, ev = _run(repo, "./pytest -q", "all is well\n")
    assert outcome == "unavailable" and "no result of pytest" in ev["reason"]
    assert ev["tests"] == {"not_counted": True}


def test_the_plugin_that_replaces_the_display_is_named_with_what_to_do(repo):
    sugar = "Test session starts (platform: linux)\n 100% ███\nResults (0.31s):\n       3 passed\n"
    outcome, ev = _run(repo, "./pytest", sugar)
    assert outcome == "unavailable"
    assert "pytest-sugar" in ev["reason"] and "-p no:sugar" in ev["reason"]


def test_a_project_that_uses_pytest_behind_another_command_is_held_to_it(repo):
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / "Makefile").write_text("check:\n\t@echo ok\n")
    assert _run(repo, "make -s check")[0] == "unavailable"
    outcome, ev = _run(repo, "./pytest -q", GOOD)
    assert outcome == "passed" and ev["tests"]["collected"] == 6


def test_pytest_is_read_whatever_started_it(repo):
    """Its own words say that tests are missing, behind `make` too."""
    (repo / "said").write_text(LOST)
    (repo / "Makefile").write_text("check:\n\t@cat said\n")
    outcome, ev = _run(repo, "make -s check")
    assert outcome == "unavailable" and ev["tests"]["internal_error"] is True


def test_a_gate_that_only_asks_which_tests_there_are_claims_none_ran(repo):
    (repo / "test_y.py").write_text("def test_a(): pass\n")
    (repo / "a b").mkdir()
    (repo / "a b" / "test_z.py").write_text("def test_a(): pass\n")
    asked = "python -m pytest -p no:cacheprovider test_y.py"
    for only in (
        "-q --collect-only",
        "-q --co",
        "-qq --co",
        "-qq --co 'a b/test_z.py'",
        "'--co'",
        "--co; echo done",
    ):
        outcome, ev = _run(repo, f"{asked} {only}", gate="probe")
        assert outcome == "passed" and "tests" not in ev, ev.get("reason")
    outcome, ev = _run(repo, "python -m pytest -qq --co 'a b/test_z.py'", gate="probe")
    assert outcome == "passed" and "tests" not in ev, "a path that holds a blank"


def test_a_gate_that_runs_no_tests_says_nothing_of_them(repo):
    (repo / "pytest.ini").write_text("[pytest]\n")
    outcome, ev = _run(repo, "echo ok", gate="lint")
    assert outcome == "passed" and "tests" not in ev


@pytest.mark.parametrize(
    ("args", "outcome", "tests"),
    [
        ("-k good", "passed", {"counted": 2, "collected": 2}),
        ("--deselect test_y.py::test_bad", "passed", {"counted": 2, "collected": 2}),
        ("--maxfail=1 -p no:randomly", "failed", {"counted": 1, "counted_percent": 33}),
        ("", "failed", {"counted": 3, "collected": 3}),
        ("-k good -v", "passed", {"counted": 2, "collected": 2}),
        ("-k good -n 2", "passed", {"counted": 2, "collected": 2}),
        ("-k nothing", "failed", None),
        ("--collect-only", "unavailable", None),  # no test ran
    ],
)
def test_a_run_that_rightly_runs_fewer_keeps_its_true_outcome(repo, args, outcome, tests):
    (repo / "pytest.ini").write_text("[pytest]\n")  # its own root, wherever the folder lies
    (repo / "test_y.py").write_text(
        "def test_bad(): assert 0\ndef test_good_1(): pass\ndef test_good_2(): pass\n"
    )
    got, ev = _run(repo, f"python -m pytest -q -p no:cacheprovider test_y.py {args}")
    assert got == outcome, ev.get("reason")
    if tests is not None and args[:9] != "--maxfail":
        assert ev["tests"] == tests
    elif tests is not None:
        assert ev["tests"]["counted"] == 1, "stopped at the first failure: failed, not unavailable"


def _status(outcome: str, evidence: dict) -> str:
    it = SimpleNamespace(gates={"g": SimpleNamespace(outcome=outcome, evidence=evidence)})
    return SN._why_notes(it, [("g", outcome)]).get("g", "")


def test_gate_status_says_what_was_counted():
    assert _status("passed", {"tests": {"counted": 6, "collected": 6}}) == "6 of 6 tests counted"
    assert "TESTS NOT COUNTED" in _status("passed", {"tests": {"not_counted": True}})
    stages = {
        "hooks": {"wall_s": 1},
        "always": {"tests": {"counted": 5, "collected": 5}},
        "selected": {"tests": {"counted": 2, "collected": 2}},
    }
    assert (
        _status("passed", {"ci_run": {"conditions": {"stages": stages}}}) == "7 of 7 tests counted"
    )
    stages["check"] = {"tests": {"not_counted": True}}
    said = _status("passed", {"ci_run": {"conditions": {"stages": stages}}})
    assert "7 of 7" in said and "TESTS NOT COUNTED in: check" in said
    assert not _status("passed", {"tests": 12}), "a tree guard's own count, no record of a run"
    assert not _status("passed", {}) and not _status("passed", {"ci_run": {"scope": "full"}})
    it = SimpleNamespace(
        gates={"g": SimpleNamespace(outcome="passed", evidence={"tests": {"not_counted": True}, "waited_s": 9, "elapsed_s": 90})}
    )  # fmt: skip
    note = SN._why_notes(it, [("g", "passed")])["g"]
    assert "TESTS NOT COUNTED" in note and "queued" in note


HOOKS = "ruff check....Passed\nunit and integration tests (CI: tests)....Passed\n"


@pytest.mark.parametrize(
    ("command", "output", "runner"),
    [
        ("uv run pytest -q tests/a.py", GOOD, "pytest"),
        ("go test ./...", "ok\n", "other"),
        ("pre-commit run --all-files --verbose", HOOKS, "other"),
        ("pre-commit run --all-files", HOOKS, "other"),
        ("pre-commit run ruff", "ruff check....Passed\n", ""),
        # a selected run leaves the hook out: its tests are stages of their own
        ("pre-commit run", HOOKS.replace("tests)....Passed", "tests)....Skipped"), ""),
    ],
)
def test_what_ran_the_tests_of_a_ci_stage(repo, command, output, runner):
    """Which runner a hook starts is not guessed from the project's hook file."""
    (repo / "pytest.ini").write_text("[pytest]\n")
    ran = CommandRun("ran", code=0, out=output)
    assert RS._tests_of(command, ran, Config.load(repo), repo) == runner


def test_what_a_hook_shows_of_pytest_is_counted_and_judged():
    """ddflow's own whole-suite call prints what each hook printed."""
    scope = SimpleNamespace(conditions={"stages": {"hooks": {"wall_s": 1.0}}})
    shown = HOOKS + "- hook id: tests\n\n"
    got = RS._judged(scope, "hooks", CommandRun("ran", code=0, out=shown + GOOD), "other")
    assert got.ran and scope.conditions["stages"]["hooks"]["tests"]["collected"] == 6
    got = RS._judged(scope, "hooks", CommandRun("ran", code=0, out=shown + LOST), "other")
    assert not got.ran and "internal error" in got.reason


def test_tests_behind_a_hook_that_hides_them_are_said_not_to_be_counted():
    scope = SimpleNamespace(conditions={"stages": {"hooks": {"wall_s": 1.0}}})
    got = RS._judged(scope, "hooks", CommandRun("ran", code=0, out=HOOKS), "other")
    assert got.ran and scope.conditions["stages"]["hooks"]["tests"] == {"not_counted": True}
    for silent in (HOOKS, ""):
        got = RS._judged(scope, "hooks", CommandRun("ran", code=0, out=silent), "pytest")
        assert not got.ran and "no result of pytest" in got.reason


def test_a_reason_does_not_hide_that_tests_were_not_counted():
    evidence = {"tests": {"not_counted": True}, "reason": "left to the scheduled run"}
    it = SimpleNamespace(
        gates={
            "g": SimpleNamespace(outcome="partial", evidence=evidence, reason=evidence["reason"])
        }
    )
    note = SN._why_notes(it, [("g", "partial")])["g"]
    assert "scheduled run" in note and "TESTS NOT COUNTED" in note


@pytest.mark.parametrize("said", [LOST, "all is well\n"])
def test_a_ci_run_does_not_pass_on_a_stage_that_lost_its_tests(project, stubs, said):  # noqa: F811
    """Neither the run nor the stage in its record."""
    fake = stubs.parent / "bin" / "pytest"
    (stubs / "said").write_text(said)
    fake.write_text(f"#!/bin/sh\ncat {stubs}/said\n")
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    res = CI.run(project, Config.load(project), base="main", for_item=True)
    assert res.status == "unavailable" and "selected" in res.reason
    assert res.scope["ran"]["selected"] == "unavailable"


def test_a_whole_suite_run_does_not_guess_what_its_test_hook_runs(project, stubs):  # noqa: F811
    """The hook of this project runs pytest by its file, and the run shows nothing of it: the exit
    code decides, and the record says that nobody counted."""
    assert "pytest" in (project / ".pre-commit-config.yaml").read_text()
    (stubs.parent / "bin" / "pre-commit").write_text(
        "#!/bin/sh\necho 'tests....Passed'\n"
        """case "$*" in *--verbose*) printf -- '- hook id: tests\\n\\nall is well\\n' ;; esac\n"""
    )
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    res = CI.run(project, Config.load(project), base="main", for_item=True, full=True)
    assert res.ok, res.reason
    assert res.run["conditions"]["stages"]["hooks"]["tests"] == {"not_counted": True}


def _ready(repo, evidence: dict) -> None:
    installed_project(repo)
    run_cli(repo, "phase", "add", "P1", "--title", "P1", "--globs", "**")
    run_cli(repo, "task", "add", "T1", "--title", "one", "--phase", "P1", "--globs", "a.py")
    code, out, err = run_cli(repo, "--json", "claim", "T1")
    assert code == 0, out + err
    tree = Path(json.loads(out)["worktree"])
    (tree / "a.py").write_text("A = 1\n")
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", "work")
    EventLog(repo, "me").append(
        "gate.passed", "T1", {"gate": "unit_tests", "by": "me", "evidence": evidence}
    )


def _landed(repo, evidence: dict):
    _ready(repo, evidence)
    return run_cli(repo, "merge", "T1")


@pytest.mark.parametrize("surface", ["cli", "mcp"])
@pytest.mark.parametrize(
    ("evidence", "told"),
    [
        ({"exit": 0, "tests": {"not_counted": True}}, {"unit_tests": ""}),
        (
            {"ci_run": {"conditions": {"stages": {"tests": {"tests": {"not_counted": True}}}}}},
            {"unit_tests": "tests"},
        ),
        ({"exit": 0, "tests": {"counted": 6, "collected": 6}}, None),
    ],
    ids=["a gate", "a stage of it", "counted"],
)
def test_the_answer_of_a_merge_holds_what_nobody_counted(repo, surface, evidence, told):
    """An agent that reads only the final answer sees it too, over MCP as in `--json`."""
    _ready(repo, evidence)
    if surface == "cli":
        code, out, err = run_cli(repo, "--json", "merge", "T1")
        assert code == 0, out + err
        answer = json.loads(out)
    else:
        answer = json.loads(rpc_call(Server(repo), "ddflow_merge", id="T1")["content"][0]["text"])
    assert answer["id"] == "T1" and answer["sha"], answer
    assert answer.get("tests_not_counted") == told and ("tests_not_counted" in answer) is bool(told)


def test_a_merge_that_opened_a_request_keeps_the_field_too():
    out = SimpleNamespace(data={"pr": "https://x/1", "tests_not_counted": {"ci": ""}, "id": "T1"})
    out.body = lambda keys: {k: out.data.get(k) for k in keys}
    assert merge_body(out, {})["tests_not_counted"] == {"ci": ""}
    out.data["pr"] = ""
    assert merge_body(out, {})["tests_not_counted"] == {"ci": ""}


def test_a_merge_names_the_tests_nobody_counted_on_a_line_of_its_own(repo):
    code, out, err = _landed(repo, {"exit": 0, "tests": {"not_counted": True}})
    assert code == 0, out + err
    (line,) = [one for one in (out + err).splitlines() if "TESTS NOT COUNTED" in one]
    assert "unit_tests" in line and "exit code" in line
    code, out, err = run_cli(repo, "report", "T1")
    assert code == 0 and "TESTS NOT COUNTED" in out, out + err


def test_a_merge_whose_tests_were_counted_says_nothing_of_it(repo):
    code, out, err = _landed(repo, {"exit": 0, "tests": {"counted": 6, "collected": 6}})
    assert code == 0 and "NOT COUNTED" not in out + err, out + err
    code, out, err = run_cli(repo, "report", "T1")
    assert code == 0 and "6 of 6 tests counted" in out, out + err
