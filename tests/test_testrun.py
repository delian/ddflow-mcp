"""`ddflow tests --run`, `--failed` and `--show`: a few lines for any stack, never a false pass."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from _cli_helpers import person_sets, run_cli
from _templates import installed_project
from _wait import wait_until

from ddflow.adapters.clock import DEFAULT as clock
from ddflow.config import Config
from ddflow.services import testrun as T
from ddflow.surfaces.tools import TOOLS


def project_with(repo: Path, command: str, runner: str = "") -> Path:
    """A project whose unit_tests command is ``command``; ``runner`` is its `[test_runner]`."""
    installed_project(repo)
    person_sets(repo, "gate", f"unit_tests = {{ command = {json.dumps(command)} }}")
    person_sets(repo, "test", "detach_after_s = 0")
    if runner:
        person_sets(repo, "test_runner", runner)
    return repo


def script(repo: Path, name: str, body: str) -> None:
    (repo / name).write_text(body)


GO = 'echo "--- FAIL: TestAdd (0.00s)"; echo "    add_test.go:9: got 3"; echo FAIL; exit 1'


def test_a_failing_run_names_the_tests_and_how_to_see_more(repo: Path) -> None:
    project_with(repo, "sh go test ./...")
    script(repo, "go", GO)
    code, out, err = run_cli(repo, "tests", "--run")
    assert code == 1, out + err
    first, *rest = out.strip().splitlines()
    assert first.startswith("tests: FAILED 1 test(s)") and "(whole, " in first
    assert rest[0].strip().startswith("TestAdd")
    assert "ddflow tests --show" in out and "ddflow tests --failed" in out


def test_rerun_narrows_to_the_failures_and_show_runs_nothing(repo: Path) -> None:
    project_with(repo, "sh go test ./...")
    script(repo, "go", 'echo "$@" >> ran.txt\n' + GO)
    out = run_cli(repo, "tests", "--run")[1]
    run_id = out.split("run ", 1)[1].split()[0]
    code, out, err = run_cli(repo, "tests", "--failed")
    assert code == 1 and "add_test.go:9: got 3" in out, out + err
    assert "-run ^(TestAdd)$" in (repo / "ran.txt").read_text().splitlines()[-1]
    before = (repo / "ran.txt").read_text()
    code, out, _ = run_cli(repo, "tests", "--show", run_id, "--ids", "TestAdd")
    assert code == 0 and "--- TestAdd" in out
    assert (repo / "ran.txt").read_text() == before


def test_an_unknown_runner_shows_the_tail_and_the_instruction(repo: Path) -> None:
    project_with(repo, "echo boom; exit 3")
    code, out, _ = run_cli(repo, "tests", "--run")
    assert code == 1 and "names no test" in out and "boom" in out
    assert "Run the project's tests yourself" in out and "Do not call it a pass" in out


def test_exit_zero_without_per_test_results_is_not_called_passed(repo: Path) -> None:
    project_with(repo, "true")
    code, out, err = run_cli(repo, "tests", "--run")
    assert code == 2, out + err  # could not tell: never the 0 of a pass (Q8d4c772c23)
    assert "exited 0" in out and "no per-test results" in out and "tests: passed" not in out


def test_no_command_is_exit_2_with_the_projects_own_instruction(repo: Path) -> None:
    installed_project(repo)
    override = repo / ".ddflow" / "prompts" / "test_fallback.md"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text("OUR WAY: {{ why }}\n")
    code, out, err = run_cli(repo, "tests", "--run")
    assert code == 2, out + err
    assert "OUR WAY: no test command is configured" in out + err


def test_a_runner_that_cannot_narrow_says_so(repo: Path) -> None:
    project_with(repo, "sh go test ./...")
    script(repo, "go", GO)
    run_cli(repo, "tests", "--run")
    person_sets(repo, "test_runner", 'kind = "custom"')
    code, out, err = run_cli(repo, "tests", "--failed")
    assert code == 2 and "cannot narrow" in out + err


@pytest.mark.parametrize(
    ("setting", "wide", "runs"),
    [
        ("when-unselectable", False, True),
        ("when-unselectable", True, False),
        ("allow", True, True),
        ("refuse", False, False),
    ],
)
def test_when_the_whole_suite_runs(setting: str, wide: bool, runs: bool) -> None:
    cfg = Config.load()
    cfg.test.whole_suite = setting
    got = T._whole(cfg, "make check", "why", wide=wide)
    assert (got.command == "make check") is runs
    assert bool(got.refused) is not runs


def test_the_answer_is_bounded_and_keeps_the_footer() -> None:
    cfg = Config.load()
    cfg.test.max_chars, cfg.test.max_failures = 600, 3
    run = T.Run("r1", "k", T.FAILED, "c", "c", "whole")
    run.failures = [{"id": f"t{n}", "why": "x" * 500} for n in range(40)]
    text = T.answer(cfg, run, "")
    assert len(text) <= 600
    assert "(+37 more)" in text or "cut at" in text
    assert text.endswith("rerun: ddflow tests --failed")


def test_only_the_newest_runs_are_kept(repo: Path) -> None:
    cfg = Config.load()
    cfg.test.keep_runs = 2
    for n in range(4):
        T._store(repo, cfg, T.Run(f"r{n}", "k", T.PASSED, "c", "c", "whole"), f"2026010{n}")
    kept = sorted(p.name for p in (repo / ".ddflow" / "local" / "testruns" / "k").glob("*.json"))
    assert kept == ["20260102-r2.json", "20260103-r3.json"]
    assert T.last_run(repo, "k").id == "r3" and T.find_run(repo, "r2").id == "r2"


def test_a_pytest_project_runs_what_the_change_reaches_and_reruns_the_failure(repo: Path) -> None:
    project_with(repo, f"{sys.executable} -m pytest -q -p no:cacheprovider")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_good():\n    assert add(1, 1) == 2\n\n"
        "def test_bad():\n    assert add(1, 1) == 3\n"
    )
    (repo / "conftest.py").write_text("")
    code, out, err = run_cli(repo, "tests", "--run")
    assert code == 1, out + err
    assert "(selected, " in out and "tests/test_calc.py::test_bad" in out and "1 passed" in out
    code, out, err = run_cli(repo, "tests", "--failed")
    assert code == 1 and "FAILED 1 test(s)" in out and "test_good" not in out, out + err
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b + (a == 1)\n")
    code, out, err = run_cli(repo, "tests", "--failed")
    assert code == 0 and "tests: passed 1 (failed, " in out, out + err


def test_a_stored_run_is_found_whatever_its_item_is_called(repo: Path) -> None:
    key = T.key_of("area/item..1", repo)
    assert "/" not in key and key != T.key_of("area-item..1", repo)
    T._store(repo, Config.load(), T.Run("r9", key, T.PASSED, "c", "c", "whole"), "20260101")
    assert T.find_run(repo, "r9").key == key


def test_no_tail_lines_shows_none_of_the_output() -> None:
    cfg = Config.load()
    cfg.test.tail_lines = 0
    run = T.Run("r1", "k", T.FAILED, "c", "c", "whole")
    text = T.details(cfg, run, "secret-line\nanother-line\n", [])
    assert "secret-line" not in text and "another-line" not in text


def test_a_very_long_item_name_still_makes_one_folder(repo: Path) -> None:
    key = T.key_of("tests/a.py::test_flow[" + "a" * 400 + "]", repo)
    T._store(repo, Config.load(), T.Run("r8", key, T.PASSED, "c", "c", "whole"), "20260101")
    assert T.find_run(repo, "r8").key == key


def test_show_says_when_a_name_is_not_in_the_output() -> None:
    run = T.Run("r1", "k", T.FAILED, "c", "c", "whole")
    text = T.details(Config.load(), run, "something else\nlast line\n", ["a.b.testLogin"])
    assert "a.b.testLogin is not named in the output" in text and "last line" in text


#: One failing output of each built-in kind: (command, output, the id it names).
KINDS = {
    "cargo": ("sh cargo test", "test math::adds ... FAILED\n", "math::adds"),
    "jest": ("sh jest", "  \u25cf math \u203a adds\n\n    expected 2\n", "math \u203a adds"),
    "ctest": (
        "sh ctest",
        "The following tests FAILED:\n\t  1 - Math.Add (Failed)\n",
        "Math.Add",
    ),
}


@pytest.mark.parametrize("kind", sorted(KINDS))
def test_each_built_in_kind_names_its_failure_and_reruns_it(repo: Path, kind: str) -> None:
    command, output, name = KINDS[kind]
    project_with(repo, command)
    script(repo, "out.txt", output)
    script(repo, command.split()[1], 'echo "$@" >> ran.txt\ncat out.txt\nexit 1\n')
    code, out, err = run_cli(repo, "tests", "--run")
    assert code == 1 and name in out, out + err
    code, out, err = run_cli(repo, "tests", "--failed")
    assert code == 1, out + err
    narrowed = (repo / "ran.txt").read_text().splitlines()[-1]
    assert name in narrowed.replace("\\", ""), narrowed


#: A declared runner (`[test_runner]`), and go beside it: (runner, output, the id it names).
DECLARED = {
    "go": ("", "--- FAIL: TestAdd (0.00s)\n", "TestAdd"),
    "junit": (
        'kind = "junit"\nmatch = "make check"\nnarrow_command = "{command} ONLY={ids}"',
        '<testsuite><testcase classname="math" name="adds"><failure message="got 3"/>'
        "</testcase></testsuite>\n",
        "math.adds",
    ),
    "custom": (
        'kind = "custom"\nmatch = "make check"\nnarrow_command = "{command} ONLY={ids}"\n'
        'failure_regex = "^BROKEN (?P<id>\\\\S+)"',
        "BROKEN suite/adds\n",
        "suite/adds",
    ),
}


@pytest.mark.parametrize("kind", sorted(DECLARED))
def test_go_and_declared_runners_name_and_narrow(repo: Path, kind: str) -> None:
    runner, output, name = DECLARED[kind]
    command = "sh go test ./..." if kind == "go" else "sh make check"
    project_with(repo, command, runner)
    script(repo, "out.txt", output)
    script(repo, command.split()[1], 'echo "$@" >> ran.txt\ncat out.txt\nexit 1\n')
    code, out, err = run_cli(repo, "tests", "--run")
    assert code == 1 and name in out, out + err
    code, out, err = run_cli(repo, "tests", "--failed")
    assert code == 1, out + err
    assert name in (repo / "ran.txt").read_text().splitlines()[-1].replace("\\", "")


def test_show_does_not_take_a_longer_name_for_the_asked_one() -> None:
    cfg = Config.load()
    cfg.test.tail_lines = 1
    run = T.Run("r1", "k", T.FAILED, "c", "c", "whole")
    out = "t.py::test_ab FAILED here-ab\nt.py::test_a FAILED here-a\n"
    text = T.details(cfg, run, out, ["t.py::test_a"])
    assert "here-ab" not in text and "here-a" in text
    one = "t.py::test_u[10] FAILED ten\nt.py::test_u[1] FAILED one\n"
    assert " ten" not in T.details(cfg, run, one, ["t.py::test_u[1]"])


def test_show_takes_a_name_only_where_it_stands_alone() -> None:
    cfg = Config.load()
    cfg.test.tail_lines = 1
    run = T.Run("r1", "k", T.FAILED, "c", "c", "whole")
    out = "t.py::test_x[test_a-legacy] FAILED other\nt.py::test_y-test_a FAILED more\nt.py::test_a FAILED mine\n"
    text = T.details(cfg, run, out, ["t.py::test_a"])
    assert "mine" in text and "other" not in text and "more" not in text
    for said in ("--- FAIL: TestAdd (0.00s)", "test math::TestAdd ... FAILED", "___ TestAdd ___"):
        assert said in T.details(cfg, run, f"noise\n{said}\n", ["TestAdd"])


def test_runs_that_could_not_run_do_not_push_out_the_failures(repo: Path) -> None:
    cfg = Config.load()
    cfg.test.keep_runs = 2
    T._store(repo, cfg, T.Run("r0", "k", T.FAILED, "c", "c", "whole"), "20260100")
    for n in range(1, 5):
        T._store(repo, cfg, T.Run(f"r{n}", "k", T.UNAVAILABLE, "c", "c", "whole"), f"2026010{n}")
    assert T.last_run(repo, "k").id == "r0"
    assert len(list((repo / ".ddflow" / "local" / "testruns" / "k").glob("*.json"))) == 3


def test_show_takes_the_traceback_not_the_summary_line_after_it() -> None:
    cfg = Config.load()
    cfg.test.tail_lines = 2
    run = T.Run("r1", "k", T.FAILED, "c", "c", "whole")
    out = (
        "t.py F\n____ TestX.test_a ____\n    assert 1 == 2\nt.py:2: AssertionError\n"
        "=== short test summary info ===\nFAILED t.py::TestX::test_a - assert 1 == 2\n"
    )
    assert "t.py:2: AssertionError" in T.details(cfg, run, out, ["t.py::TestX::test_a"])
    for said in ("failed: test_a,test_b", "(test_a)", "running test_a]"):
        assert "is not named" not in T.details(cfg, run, f"{said}\n", ["test_a"]), said


def test_show_takes_the_section_of_the_right_class_and_file() -> None:
    cfg = Config.load()
    cfg.test.tail_lines = 1
    run = T.Run("r1", "k", T.FAILED, "c", "c", "whole")
    out = (
        "____ A.test_a ____\nin-a\nt.py:1: E\n____ B.test_a ____\nin-b\nt.py:2: E\n"
        "____ test_z ____\nfirst-file\none.py:3: E\n____ test_z ____\nsecond-file\ntwo.py:4: E\n"
    )
    shown = T.details(cfg, run, out, ["t.py::B::test_a"])
    assert "in-b" in shown and "in-a" not in shown
    shown = T.details(cfg, run, out, ["two.py::test_z"])
    assert "second-file" in shown and "first-file" not in shown


def test_a_rerun_of_only_some_failures_says_so() -> None:
    why = "the failures of run r0, the first 100 of 150"
    run = T.Run("r1", "k", T.PASSED, "c", "c", "failed", why=why, passed=100)
    assert "the first 100 of 150" in T.headline(run)


def test_show_takes_the_tests_own_section_not_one_that_only_calls_into_its_file() -> None:
    cfg = Config.load()
    cfg.test.tail_lines = 2
    run = T.Run("r1", "k", T.FAILED, "c", "c", "whole")
    out = (
        "____ test_s ____\nin-a\na.py:7: in test_s\nb.py:12: AssertionError\n"
        "____ test_s ____\nin-b\nb.py:3: AssertionError\n"
    )
    shown = T.details(cfg, run, out, ["b.py::test_s"])
    assert "in-b" in shown and "in-a" not in shown


def test_show_takes_the_section_of_a_setup_or_teardown_error() -> None:
    cfg = Config.load()
    run = T.Run("r1", "k", T.FAILED, "c", "c", "whole")
    for stage in ("setup", "teardown"):
        out = (
            f"==== ERRORS ====\n____ ERROR at {stage} of TestFoo.test_bar ____\n"
            "x.py:5: RuntimeError\n=== short test summary info ===\n"
            "ERROR x.py::TestFoo::test_bar - RuntimeError\n"
        )
        assert "x.py:5: RuntimeError" in T.details(cfg, run, out, ["x.py::TestFoo::test_bar"])


def test_show_takes_the_section_whose_path_holds_spaces() -> None:
    cfg = Config.load()
    cfg.test.tail_lines = 2
    run = T.Run("r1", "k", T.FAILED, "c", "c", "whole")
    out = (
        "____ test_s ____\nin-a\nmy tests/a.py:7: AssertionError\n"
        "____ test_s ____\n    part = text[1:2:]\nin-b\nmy tests/b.py:3: AssertionError\n"
    )
    shown = T.details(cfg, run, out, ["my tests/b.py::test_s"])
    assert "text[1:2:]" in shown and "in-a" not in shown


SLOW = 'sleep 4; echo "--- FAIL: TestSlow (4.00s)"; exit 1'


def test_a_long_run_detaches_and_show_has_its_result_later(repo: Path) -> None:
    project_with(repo, "sh go test ./...")
    script(repo, "go", SLOW)
    person_sets(repo, "test", "detach_after_s = 1")
    code, out, err = run_cli(repo, "tests", "--run")
    assert code == 2 and "still running" in out, out + err
    run_id = out.split("run ", 1)[1].split()[0]

    def done() -> bool:
        return "still running" not in run_cli(repo, "tests", "--show", run_id)[1]

    wait_until(done, what="the detached run to finish", timeout=60, poll=1)
    out = run_cli(repo, "tests", "--show", run_id)[1]
    assert "FAILED 1 test(s)" in out and "TestSlow" in out


def test_a_short_run_answers_at_once_even_when_runs_may_detach(repo: Path) -> None:
    project_with(repo, "sh go test ./...")
    script(repo, "go", GO)
    person_sets(repo, "test", "detach_after_s = 120")
    code, out, err = run_cli(repo, "tests", "--run")
    assert code == 1 and "TestAdd" in out and "still running" not in out, out + err


def test_a_detached_run_that_died_is_not_a_result(repo: Path) -> None:
    cfg = Config.load()
    run = T.Run("r7", "k", T.RUNNING, "c", "c", "whole", deadline=clock.wall() + 600)
    T._store(repo, cfg, run, "20260101")
    folder = repo / ".ddflow" / "local" / "testruns" / "k"
    (folder / "20260101-r7.pid").write_text(str(2**22 + 12345))
    found = T.find_run(repo, "r7")
    assert found.status == T.UNAVAILABLE and "ended without a result" in found.reason
    assert T.last_run(repo, "k") is None


def test_a_detached_run_past_its_deadline_is_not_running_for_ever(repo: Path) -> None:
    run = T.Run("r6", "k", T.RUNNING, "c", "c", "whole", deadline=clock.wall() - 1)
    T._store(repo, Config.load(), run, "20260101")
    (repo / ".ddflow" / "local" / "testruns" / "k" / "20260101-r6.pid").write_text("1")
    assert T.find_run(repo, "r6").status == T.UNAVAILABLE


def test_the_launcher_never_overwrites_the_childs_result(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Config.load()

    def quick(command: str, cwd: Path, log: Path, plan=None) -> int:
        # The child has stored its result before the launcher gets to run again.
        done = T.find_run(repo, "r5")
        done.status = T.PASSED
        T._store(repo, cfg, done, "99990101")
        return 1

    monkeypatch.setattr(T.jobs, "launch", quick)
    T.detach(repo, cfg, repo, T.Run("r5", "k", T.RUNNING, "c", "c", "whole"), ["tests"], "", 60)
    assert T.find_run(repo, "r5").status == T.PASSED


def test_the_run_just_stored_is_not_pruned_by_its_own_storing(repo: Path) -> None:
    cfg = Config.load()
    cfg.test.keep_runs = 1
    old = T.Run("r1", "k", T.RUNNING, "c", "c", "whole", deadline=clock.wall() + 600)
    T._store(repo, cfg, old, "20260101")
    T._store(repo, cfg, T.Run("r2", "k", T.PASSED, "c", "c", "whole"), "20260102")
    old.status = T.FAILED
    T._store(repo, cfg, old, "20260103")
    assert T.find_run(repo, "r1").status == T.FAILED


def test_a_suggested_command_is_quoted_for_a_shell(repo: Path) -> None:
    installed_project(repo)
    (repo / "Makefile").write_text("test:\n\techo\n")
    out = run_cli(repo, "tests", "--run")
    assert "gate.unit_tests.command 'make test'" in out[1] + out[2]
    assert len(T.new_id()) > 9


def test_the_mcp_tool_runs_and_shows(repo: Path) -> None:
    project_with(repo, "sh go test ./...")
    script(repo, "go", GO)
    ran = TOOLS["ddflow_tests"]["api"](repo, {"run": True}, "", repo)
    assert ran.exit == 1 and "TestAdd" in ran.data["text"]
    shown = TOOLS["ddflow_tests"]["api"](repo, {"show": ran.data["id"]}, "", repo)
    assert "add_test.go:9" in shown.data["text"]


@pytest.mark.parametrize("advise", [True, False])
def test_the_launch_brief_follows_the_advise_setting(repo: Path, advise: bool) -> None:
    installed_project(repo, ["task", "add", "T1", "--title", "one", "--globs", "a/*"])
    person_sets(repo, "test", f"advise = {str(advise).lower()}")
    code, out, err = run_cli(repo, "brief", "--for-agent", "sub-1", "T1")
    assert code == 0, err
    assert ("ddflow tests --run --item T1" in out) is advise
    assert ("--show" in out) is advise


@pytest.mark.parametrize(
    ("file", "text", "command"),
    [
        ("Cargo.toml", "[package]\nname = 'x'\n", "cargo test"),
        ("go.mod", "module x\n", "go test ./..."),
        ("package.json", '{"scripts": {"test": "jest"}}', "npm test --silent"),
    ],
)
def test_no_command_suggests_one_from_the_projects_files_and_runs_none(
    repo: Path, file: str, text: str, command: str
) -> None:
    installed_project(repo)
    (repo / file).write_text(text)
    code, out, err = run_cli(repo, "tests", "--run")
    assert code == 2, out + err
    assert f"gate.unit_tests.command '{command}'" in out + err


def test_a_detached_runs_files_share_one_name_so_pruning_takes_them_all(repo: Path) -> None:
    project_with(repo, "sh go test ./...")
    script(repo, "go", GO)
    person_sets(repo, "test", "detach_after_s = 120")
    run_cli(repo, "tests", "--run")
    kept = (repo / ".ddflow" / "local" / "testruns").glob("*/*")
    assert len({p.stem for p in kept if p.is_file()}) == 1


def test_a_run_just_launched_is_running_and_one_with_no_time_limit_stays_so(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Config.load()
    monkeypatch.setattr(T.jobs, "launch", lambda *a, **k: 1)
    for run_id, limit in (("r4", 600), ("r3", 0)):
        T.detach(repo, cfg, repo, T.Run(run_id, "k", T.RUNNING, "c", "c", "whole"), [], "", limit)
    later = clock.wall() + 86400
    assert T.find_run(repo, "r4").status == T.RUNNING
    monkeypatch.setattr(T.CLOCK, "wall", lambda: later, raising=False)
    assert T.find_run(repo, "r4").status == T.UNAVAILABLE
    assert T.find_run(repo, "r3").status == T.RUNNING


def test_the_child_writes_beside_the_record_its_launcher_made(repo: Path) -> None:
    cfg = Config.load()
    installed_project(repo)
    T._store(repo, cfg, T.Run("r2", "k", T.RUNNING, "true", "true", "selected"), "20200101")
    T.execute(repo, cfg, repo, "k", T.Plan("true", "true", "selected"), 60, run_id="r2")
    names = {p.name for p in (repo / ".ddflow" / "local" / "testruns" / "k").iterdir()}
    assert names == {"20200101-r2.json", "20200101-r2.log"}


def test_the_mcp_tool_detaches_a_long_run_and_shows_its_result(repo: Path) -> None:
    project_with(repo, "sh go test ./...")
    script(repo, "go", SLOW)
    person_sets(repo, "test", "detach_after_s = 1")
    ran = TOOLS["ddflow_tests"]["api"](repo, {"run": True}, "", repo)
    assert ran.exit == 2 and ran.data["status"] == T.RUNNING
    want = {"show": ran.data["id"]}

    def shown() -> str:
        return TOOLS["ddflow_tests"]["api"](repo, want, "", repo).data["text"]

    wait_until(lambda: "still running" not in shown(), what="the run", timeout=60, poll=1)
    assert "TestSlow" in shown()


def test_a_run_with_no_time_limit_and_no_pid_is_given_up_after_the_grace(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Config.load()
    monkeypatch.setattr(T.jobs, "launch", lambda *a, **k: 1)
    T.detach(repo, cfg, repo, T.Run("r8", "k", T.RUNNING, "c", "c", "whole"), [], "", 0)
    next((repo / ".ddflow" / "local" / "testruns" / "k").glob("*-r8.pid")).unlink()
    assert T.find_run(repo, "r8").status == T.RUNNING
    later = clock.wall() + cfg.test.detach_grace_s + 1
    monkeypatch.setattr(T.CLOCK, "wall", lambda: later, raising=False)
    assert T.find_run(repo, "r8").status == T.UNAVAILABLE
