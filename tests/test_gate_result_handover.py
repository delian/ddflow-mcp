"""A gate's finished result survives a newer ddflow arriving while its command ran
(B-ci-result-lost-on-version-bump-mid-run).

The refused writer is the `ddflow gate run` process: it holds the code it started with, and the log
guard rightly refuses it once the log is stamped by a newer minor. The result is kept in a local
file, and a fresh process of the newer ddflow records it. The guard is not changed.

Each test runs ddflow from a COPY of the package, which the gate's own command raises.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from _templates import installed_project

import ddflow
from ddflow.adapters import env as ENV
from ddflow.adapters import proc
from ddflow.config import Config
from ddflow.core import clock
from ddflow.infra.log import EventLog
from ddflow.services import leasekeep
from ddflow.services.gates import handover as HO

ROOT = Path(__file__).resolve().parents[1]


def _copy(tmp_path: Path) -> Path:
    """A source tree of its own, so that raising its version touches nothing else."""
    copy = tmp_path / "copy"
    skip = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(ROOT / "ddflow", copy / "ddflow", ignore=skip)
    shutil.copy(ROOT / "pyproject.toml", copy / "pyproject.toml")
    return copy


def _ddflow(copy: Path, repo: Path, *argv: str) -> tuple[int, str]:
    child = {**ENV.SystemEnv().snapshot(), "PYTHONPATH": str(copy), "DDFLOW_AGENT": "lane"}
    p = proc.run(
        [sys.executable, "-P", "-m", "ddflow", "--repo", str(repo), *argv],
        env=child, cwd=repo, capture_output=True, text=True, timeout=600,
    )  # fmt: skip
    return p.returncode, p.stdout + p.stderr


def _raise(copy: Path, version: str, fmt: int = 0) -> str:
    """The shell lines that make ``copy`` a newer ddflow."""
    lines = f"sed -i 's/^__version__ = .*/__version__ = \"{version}\"/' {copy}/ddflow/__init__.py\n"
    if fmt:
        lines += f"sed -i 's/^FORMAT_LEVEL = .*/FORMAT_LEVEL = {fmt}/' {copy}/ddflow/__init__.py\n"
    return lines


def _project(
    repo: Path, copy: Path, version: str, fmt: int = 0, newer_at: Path | None = None
) -> None:
    """A gate whose command counts its runs, raises the copy to ``version`` and lets that newer
    ddflow write to the log, as a merge of main does under a running lane."""
    installed_project(repo)
    (repo / ".ddflow" / "config.toml").write_text(
        '[worktree]\nenabled = false\n[gate.unit_tests]\ncommand = "sh .gate.sh"\n'
    )
    raised = newer_at or copy  # elsewhere: another machine's upgrade, nothing new on disk here
    newer = f"PYTHONPATH={raised} {sys.executable} -P -m ddflow --repo {repo} --agent newer"
    (repo / ".gate.sh").write_text(
        "echo ran >> ran.log\n"
        + _raise(raised, version, fmt)
        + f"DDFLOW_RUNNING_GATE= {newer} session note --text newer >newer.log 2>&1\n"
    )
    (repo / ".gitignore").write_text("*.log\n")
    proc.run(["git", "-C", str(repo), "add", "-A"], check=True)
    proc.run(["git", "-C", str(repo), "commit", "-qm", "gate"], check=True)
    code, said = _ddflow(copy, repo, "task", "add", "T1", "--title", "t", "--globs", "*.py")
    assert code == 0, said


def _outcomes(repo: Path) -> list:
    return [
        e
        for e in EventLog(repo, "reader").read_all()
        if e.kind.startswith("gate.") and e.kind != "gate.started" and e.subject == "T1"
    ]


@pytest.mark.parametrize("version", ["99.0.0", "0.99.0"])
def test_a_newer_ddflow_arriving_mid_run_still_records_the_result_once(repo, tmp_path, version):
    copy = _copy(tmp_path)
    _project(repo, copy, version)

    code, said = _ddflow(copy, repo, "gate", "run", "T1", "unit_tests")

    assert (repo / "newer.log").read_text(), "the newer ddflow wrote nothing"
    assert code == 0, said
    (done,) = _outcomes(repo)
    assert done.kind == "gate.passed" and done.data["gate"] == "unit_tests", done
    assert (repo / "ran.log").read_text() == "ran\n"  # the command was not run again
    assert not list((repo / ".ddflow" / "local" / "handover").glob("*.json"))


def test_a_newer_format_level_arriving_mid_run_is_handed_over_too(repo, tmp_path):
    copy = _copy(tmp_path)
    major, minor, patch = ddflow.__version__.split(".")
    # a newer PATCH writes along with older ones, so only the format level can refuse
    _project(repo, copy, f"{major}.{minor}.{int(patch) + 1}", fmt=99)

    code, said = _ddflow(copy, repo, "gate", "run", "T1", "unit_tests")

    assert code == 0, said
    assert "\nFORMAT_LEVEL = 99\n" in (copy / "ddflow" / "__init__.py").read_text()
    assert [e.kind for e in _outcomes(repo)] == ["gate.passed"]
    assert (repo / "ran.log").read_text() == "ran\n"


def _refused_for_want_of_a_newer_one(repo: Path, tmp_path: Path) -> Path:
    copy, other = _copy(tmp_path), _copy(tmp_path / "other")
    _project(repo, copy, "99.0.0", newer_at=other)

    code, said = _ddflow(copy, repo, "gate", "run", "T1", "unit_tests")

    (kept,) = (repo / ".ddflow" / "local" / "handover").glob("*.json")
    assert code == 3 and str(kept) in said and f"--repo {repo}" in said, said
    body = json.loads(kept.read_text())
    assert (body["item"], body["agent"], body["command"]) == ("T1", "lane", "sh .gate.sh"), body
    assert not _outcomes(repo)
    return copy


def test_with_no_newer_ddflow_the_result_is_kept_and_a_later_run_records_it(repo, tmp_path):
    copy = _refused_for_want_of_a_newer_one(repo, tmp_path)
    proc.run(["sh", "-c", _raise(copy, "99.0.0")], check=True)  # the upgrade

    code, said = _ddflow(copy, repo, "gate", "run", "T1", "unit_tests")

    assert code == 0, said
    assert [e.kind for e in _outcomes(repo)] == ["gate.passed"]
    assert (repo / "ran.log").read_text() == "ran\n"  # not tested again


def test_a_kept_result_of_a_tree_that_moved_on_is_never_a_pass(repo, tmp_path):
    copy = _refused_for_want_of_a_newer_one(repo, tmp_path)
    proc.run(["sh", "-c", _raise(copy, "99.0.0")], check=True)
    (repo / "more.py").write_text("x = 1\n")
    proc.run(["git", "-C", str(repo), "add", "more.py"], check=True)
    proc.run(["git", "-C", str(repo), "commit", "-qm", "more"], check=True)

    code, said = _ddflow(copy, repo, "gate", "run", "T1", "unit_tests")

    assert code == 3 and "superseded" in said, said
    assert not _outcomes(repo)


def _log(repo: Path) -> EventLog:
    installed_project(repo)
    return EventLog(repo, "lane")


def _kept(at: str = "9999") -> HO.KeptResult:
    return HO.KeptResult("passed", {"exit": 0}, "abc+clean", at)


def test_a_file_without_its_start_in_the_log_is_not_taken_up(repo):
    log = _log(repo)
    HO.keep_result(repo, "T1", "unit_tests", "lane", _kept())

    assert HO.taken_up_result(log, repo, "T1", "unit_tests") is None


def test_a_run_settled_since_and_a_damaged_file_are_dropped(repo):
    log = _log(repo)
    log.append("gate.started", "T1", {"gate": "unit_tests"})
    HO.keep_result(repo, "T1", "unit_tests", "lane", _kept(clock.now_iso()))
    assert HO.taken_up_result(log, repo, "T1", "unit_tests") is not None
    started_at = clock.now_iso()
    HO.keep_result(repo, "T1", "unit_tests", "lane", _kept(started_at))
    mine = {"gate": "unit_tests", "reason": "x", "evidence": {"started_tree_sha": "abc+clean"}}
    log.append("gate.failed", "T1", mine)
    other = {"gate": "unit_tests", "evidence": {"started_tree_sha": "def+clean"}}
    log.append("gate.passed", "T1", other)  # the same agent's run of another tree

    assert HO.recorded_outcome(log, "T1", "unit_tests", started_at, "abc+clean") == "failed"
    assert HO.taken_up_result(log, repo, "T1", "unit_tests") is None
    folder = repo / ".ddflow" / "local" / "handover"
    assert not list(folder.glob("*.json"))
    HO.keep_result(repo, "T1", "unit_tests", "lane", _kept())
    next(folder.glob("*.json")).write_text("{not json")
    assert HO.taken_up_result(log, repo, "T1", "unit_tests") is None and not list(
        folder.glob("*.json")
    )


def _answers(monkeypatch, *answers: tuple[int, str]) -> list:
    asked: list = []
    left = iter(answers)

    def fresh(repo, agent, words, timeout_s):
        asked.append(words)
        code, out = next(left)
        return SimpleNamespace(returncode=code, stdout=out, stderr="")

    monkeypatch.setattr(HO, "_new_process", fresh)
    monkeypatch.setattr(HO, "PAUSE_S", 0)
    monkeypatch.setattr(HO, "_newer_installed", lambda: "99.0.0")
    return asked


def test_a_package_half_replaced_is_tried_again_a_few_times(repo, monkeypatch):
    done = '{"schema": "gate_run@1", "id": "T1", "gate": "unit_tests", "outcome": "passed"}'
    asked = _answers(monkeypatch, (1, "Traceback"), (2, '{"refusal": "two versions"}'), (0, done))

    got = HO.hand_over(repo, "T1", "unit_tests", "lane", HO.SkewRefused("newer"))

    assert got.exit == 0 and got.data["outcome"] == "passed" and len(asked) == 3
    asked = _answers(monkeypatch, *[(1, "Traceback")] * HO.TRIES)
    got = HO.hand_over(repo, "T1", "unit_tests", "lane", HO.SkewRefused("newer"))
    assert got.exit == 3 and len(asked) == HO.TRIES


def test_a_lease_is_renewed_through_the_newer_ddflow(repo, monkeypatch):
    asked = _answers(monkeypatch, (0, ""))

    def refused(*_args, **_kwargs):
        raise HO.SkewRefused("newer")

    monkeypatch.setattr(leasekeep.L, "renew", refused)
    it = SimpleNamespace(id="T1", lease=SimpleNamespace(holder="lane"))

    leasekeep.keeper(EventLog(repo, "lane"), Config(), it)()

    assert asked == [["heartbeat", "T1"]]


def test_agents_whose_names_read_alike_keep_their_own_results(repo):
    log_of = {name: EventLog(repo, name) for name in ("a.b", "a_b")}
    installed_project(repo)
    for name, log in log_of.items():
        log.append("gate.started", "T1", {"gate": "unit_tests"})
        HO.keep_result(repo, "T1", "unit_tests", name, _kept(clock.now_iso())._replace(result=name))

    taken = {n: HO.taken_up_result(log, repo, "T1", "unit_tests") for n, log in log_of.items()}

    assert {n: kept.result for n, kept in taken.items()} == {"a.b": "a.b", "a_b": "a_b"}
    assert HO.result_pending(log_of["a.b"], repo, "T1", "unit_tests")
    assert not HO.result_pending(EventLog(repo, "someone"), repo, "T1", "unit_tests")


def test_another_agents_outcome_is_not_this_runs_and_a_bad_time_is_damage(repo):
    log = _log(repo)
    started_at = clock.now_iso()
    theirs = {"gate": "unit_tests", "evidence": {"started_tree_sha": "abc+clean"}}
    EventLog(repo, "other").append("gate.passed", "T1", theirs)

    assert HO.recorded_outcome(log, "T1", "unit_tests", started_at, "abc+clean") == ""

    HO.keep_result(repo, "T1", "unit_tests", "lane", _kept(None))
    assert HO.taken_up_result(log, repo, "T1", "unit_tests") is None
    assert not list((repo / ".ddflow" / "local" / "handover").glob("*.json"))


@pytest.mark.parametrize("error", ["timeout", "cannot start"])
def test_a_fresh_process_that_does_not_finish_leaves_the_kept_result_named(
    repo, monkeypatch, error
):
    tries: list = []

    def never(*_args, **_kwargs):
        tries.append(1)
        return SimpleNamespace(
            returncode=None, stdout="", stderr="", error=error, timed_out=error == "timeout"
        )

    monkeypatch.setattr(HO, "_new_process", never)
    monkeypatch.setattr(HO, "PAUSE_S", 0)
    monkeypatch.setattr(HO, "_newer_installed", lambda: "99.0.0")

    got = HO.hand_over(repo, "T1", "unit_tests", "lane", HO.SkewRefused("newer"))

    assert got.exit == 3 and "kept in" in got.reason and error in got.reason, got
    assert len(tries) == (1 if error == "timeout" else HO.TRIES)


def test_a_start_already_settled_does_not_vouch_for_a_later_file(repo):
    log = _log(repo)
    log.append("gate.started", "T1", {"gate": "unit_tests"})
    log.append("gate.failed", "T1", {"gate": "unit_tests", "reason": "x"})
    HO.keep_result(repo, "T1", "unit_tests", "lane", _kept(clock.now_iso()))

    assert HO.taken_up_result(log, repo, "T1", "unit_tests") is None
    assert not HO.result_pending(log, repo, "T1", "unit_tests")


def test_the_recovery_command_survives_a_project_path_with_spaces(tmp_path, monkeypatch):
    monkeypatch.setattr(HO, "_newer_installed", lambda: "")
    repo = tmp_path / "my project"

    got = HO.hand_over(repo, "T1", "unit_tests", "lane", HO.SkewRefused("newer"))

    assert f"--repo '{repo}' --agent lane gate run T1 unit_tests" in got.reason, got.reason
