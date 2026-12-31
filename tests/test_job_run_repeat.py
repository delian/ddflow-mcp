"""`job run` repeated for the same item and command answers with the first job (B-job-run-repeat-runs-twice).

A client can report a call as failed although it ran, and the agent then runs it again: that must
not start a second copy of the work. A wanted second copy is asked for with `again`.

Ports and adapters: none new. The jobs are real processes started by the code under test.
"""

from __future__ import annotations

import json
import shlex
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _cli_helpers import run_setup
from conftest import run_cli

from ddflow.api import jobs as AJ


@pytest.fixture
def held(tmp_path: Path):
    """A command that runs until the test is over."""
    hold = tmp_path / "hold-job"
    hold.touch()
    yield f"for i in $(seq 36000); do [ -e {shlex.quote(str(hold))} ] || break; sleep 0.1; done"
    hold.unlink(missing_ok=True)


@pytest.fixture
def project(repo: Path) -> Path:
    steps = [["init"]]
    for item in ("T", "U"):
        steps.append(["task", "add", item, "--title", f"{item} fixture", "--globs", f"{item}.py"])
    run_setup(repo, *steps)
    for item in ("T", "U"):
        code, _o, err = run_cli(repo, "claim", item, "--no-worktree", agent="w")
        assert code == 0, err
    return repo


def _run(repo: Path, command: str, item: str = "T", **kw):
    out = AJ.job_run(repo, item, command, agent="w", **kw)
    assert out.exit == 0, out.reason
    return out.data


def _count(repo: Path) -> int:
    _c, out, _e = run_cli(repo, "--json", "job", "list", "--all", agent="w")
    return len(json.loads(out))


def _exited(data) -> None:
    end = time.time() + 30
    while "ddflow-job-exit:" not in Path(data["log"]).read_text(errors="replace"):
        assert time.time() < end, "the job did not finish"
        time.sleep(0.05)


def test_the_same_command_while_the_first_runs_answers_with_the_first_job(project, held):
    first = _run(project, held)
    second = _run(project, held)
    assert second["id"] == first["id"] and second["log"] == first["log"]
    assert "running" in second["already"] and "--again" in second["already"]
    assert _count(project) == 1


def test_a_second_copy_can_still_be_asked_for(project, held):
    first = _run(project, held)
    second = _run(project, held, again=True)
    assert second["id"] != first["id"] and "already" not in second
    assert _count(project) == 2


def test_right_after_it_succeeded_is_a_repeat_and_later_is_not(project, monkeypatch):
    first = _run(project, "true")
    _exited(first)
    assert _run(project, "true")["id"] == first["id"]
    monkeypatch.setattr(AJ, "REPEAT_WINDOW_S", 0)
    assert _run(project, "true")["id"] != first["id"]


def test_a_failed_job_may_be_run_again_at_once(project):
    first = _run(project, "false")
    _exited(first)
    assert _run(project, "false")["id"] != first["id"]


def test_an_older_success_does_not_hide_a_newer_failure(project, tmp_path):
    flag = tmp_path / "fail"
    command = f"test ! -e {shlex.quote(str(flag))}"
    first = _run(project, command)
    _exited(first)
    flag.touch()
    second = _run(project, command, again=True)
    _exited(second)
    third = _run(project, command)
    assert third["id"] not in (first["id"], second["id"]) and "already" not in third


def test_a_running_job_answers_although_a_newer_copy_has_ended(project, tmp_path):
    flag = tmp_path / "quick"
    held = tmp_path / "held"
    held.touch()
    past = tmp_path / "past-the-check"
    command = (
        f"test -e {shlex.quote(str(flag))} && exit 1; : > {shlex.quote(str(past))}; "
        f"for i in $(seq 36000); do [ -e {shlex.quote(str(held))} ] || break; sleep 0.1; done"
    )
    try:
        first = _run(project, command)
        end = time.time() + 30
        while not past.exists():  # the first job is past its check of the flag
            assert time.time() < end, "the first job did not start"
            time.sleep(0.05)
        flag.touch()
        _exited(_run(project, command, again=True))
        assert _run(project, command)["id"] == first["id"]
    finally:
        held.unlink()


def test_another_command_item_or_folder_is_not_a_repeat(project, held, tmp_path):
    first = _run(project, held)
    other = [
        _run(project, held + " # other"),
        _run(project, held, item="U"),
        _run(project, held, cwd=str(tmp_path)),
    ]
    assert len({first["id"], *(d["id"] for d in other)}) == 4


def test_a_path_the_log_redacts_neither_hides_nor_fakes_a_repeat(project, held):
    one, two = (f"{held} # /home/nobody/data/{name}.yaml" for name in ("one", "two"))
    first = _run(project, one)
    assert _run(project, one)["id"] == first["id"]
    assert _run(project, two)["id"] != first["id"]


def test_a_list_that_cannot_be_written_does_not_report_a_started_job_as_failed(project, held):
    AJ._launched(project, "T", held, project).mkdir(parents=True)  # a folder where the file goes
    first = _run(project, held)
    assert first["id"] and _count(project) == 1


def test_a_list_that_cannot_be_read_starts_the_job(project, held):
    ran = AJ._launched(project, "T", held, project)
    ran.parent.mkdir(parents=True, exist_ok=True)
    ran.write_bytes(b"\xff\xfe not text")
    assert _run(project, held)["id"] and _count(project) == 1


def test_two_calls_at_the_same_moment_start_one_job(project, held):
    got: list[str] = []
    calls = [
        threading.Thread(target=lambda: got.append(_run(project, held)["id"])) for _ in range(4)
    ]
    for t in calls:
        t.start()
    for t in calls:
        t.join()
    assert len(got) == 4 and len(set(got)) == 1
    assert _count(project) == 1


def test_the_command_line_says_that_nothing_was_started(project, held):
    args = ("job", "run", "T", held)
    run_cli(project, *args, agent="w")
    code, out, err = run_cli(project, *args, agent="w")
    assert code == 0 and "nothing was started" in out + err, out + err
    code, out, err = run_cli(project, *args, "--again", agent="w")
    assert code == 0 and "running as pid" in out, out + err
    assert _count(project) == 2
