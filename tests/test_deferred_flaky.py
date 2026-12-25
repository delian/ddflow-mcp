"""A scheduled whole-suite run that is red only from tests that pass on their own (B29e239b4b5).

One load-dependent test in 34,000 kept every waiting merge unsettled for ever. The operator's rule
(Q279ed96390): at most `[ci].full_suite_flaky_max` (5) flaky tests, each passing twice alone at the
same commit, settle the merges; a merge that added or changed one of them keeps waiting. A flaky test
is named and filed, never counted as passed in silence, and a test that fails again keeps main red.

Everything goes through `ddflow ci deferred --run` on a real pytest project. A test is made flaky by a
file outside the repository that counts its runs.
"""

from __future__ import annotations

import sys

import pytest
from conftest import run_cli
from helpers import git as _git

from ddflow.api import cirun
from ddflow.api._base import _load
from ddflow.infra.log import EventLog
from ddflow.services.ci import deferred_run as DR

LEFT = {"scope": "selected", "deferred": True}


@pytest.fixture
def project(repo, monkeypatch, tmp_path):
    """``land(item, files)``: a commit on main as the item's completed landing."""
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    run_cli(repo, "init")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_base.py").write_text("def test_base():\n    pass\n")
    config(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "project")

    def land(item: str, files: dict[str, str]) -> str:
        for name, text in files.items():
            (repo / name).write_text(text)
        _git(repo, "add", *files)
        _git(repo, "commit", "-qm", f"merge {item}")
        sha = _git(repo, "rev-parse", "HEAD").strip()
        log = EventLog(repo)
        log.append("task.added", item, {"title": item, "globs": [f"{item}.py"]})
        log.append("worktree.merged", item, {"sha": sha, "base": "main"})
        log.append("gate.partial", item, {"gate": "unit_tests", "evidence": LEFT, "reason": "left"})
        log.append("item.completed", item, {"deferred_covered": ["unit_tests"]})
        return sha

    return land


def config(repo, ci: str = "") -> None:
    (repo / ".ddflow" / "config.toml").write_text(
        '[gates]\ntask_pipeline = ["unit_tests", "merge"]\n[bugs]\nfile_task = false\n'
        f'[gate.unit_tests]\ncommand = "{sys.executable} -m pytest -q -p no:cacheprovider tests"\n'
        f"[ci]\n{ci}"
    )


def fails_on(tmp_path, name: str, *runs: int) -> str:
    """A test that fails on its given runs (1 is the first) and passes on every other."""
    count = tmp_path / f"{name}.runs"
    return (
        f"import pathlib\n\n\ndef test_{name}():\n    p = pathlib.Path({str(count)!r})\n"
        "    n = int(p.read_text()) + 1 if p.exists() else 1\n    p.write_text(str(n))\n"
        f"    assert n not in {runs!r}, f'run {{n}}'\n"
    )


def _outcome(repo, item: str) -> str:
    return _load(repo, "")[2].items[item].gates["unit_tests"].outcome


def _pending(repo) -> list[str]:
    return sorted(r.item for r in DR.store_for(repo).requests())


def _bugs(repo):
    return [b for b in _load(repo, "")[2].bugs.values() if b.open]


def test_a_run_red_only_from_a_flaky_test_settles_the_merges_and_names_it(repo, project, tmp_path):
    project("ADDS", {"tests/test_f.py": fails_on(tmp_path, "f", 1)})
    project("AFTER", {"a.py": "A = 1\n"})
    out = cirun.deferred(repo, run=True)
    assert out.data["flaky"] == ["tests/test_f.py::test_f"], out.data
    assert (
        out.data["state"] == "passed" and "tests/test_f.py::test_f" in out.reason + out.data["why"]
    )
    assert _outcome(repo, "AFTER") == "passed"
    # the merge that added the flaky test does not settle on it
    assert _outcome(repo, "ADDS") == "partial" and _pending(repo) == ["ADDS"]
    rec = _load(repo, "")[2].items["AFTER"].gates["unit_tests"]
    assert "flaky" in rec.evidence["note"] and "test_f" in rec.evidence["note"]


def test_the_flaky_test_is_filed_once_and_marked_flaky(repo, project, tmp_path):
    project("ADDS", {"tests/test_f.py": fails_on(tmp_path, "f", 1)})
    cirun.deferred(repo, run=True)
    (bug,) = _bugs(repo)
    assert bug.test_ids == ["tests/test_f.py::test_f"] and "test_f" in bug.title
    (tmp_path / "f.runs").unlink()  # the next run sees it fail once more
    cirun.deferred(repo, run=True)
    (again,) = _bugs(repo)
    assert again.id == bug.id and again.flaky


def test_a_bug_a_person_filed_for_the_test_is_used(repo, project, tmp_path):
    from ddflow.api.knowledge import bug_found

    project("ADDS", {"tests/test_f.py": fails_on(tmp_path, "f", 1)})
    bug_found(repo, id="B1", summary="test_f is flaky", test_ids=["tests/test_f.py::test_f"])
    cirun.deferred(repo, run=True)
    (bug,) = _bugs(repo)
    assert bug.id == "B1" and bug.flaky


def test_two_flaky_tests_of_one_file_are_two_bugs(repo, project, tmp_path):
    one, two = fails_on(tmp_path, "one", 1), fails_on(tmp_path, "two", 1)
    project("ADDS", {"tests/test_f.py": one + "\n\n" + two.partition("\n\n\n")[2]})
    out = cirun.deferred(repo, run=True)
    assert len(out.data["flaky"]) == 2
    assert sorted(b.test_ids for b in _bugs(repo)) == [
        ["tests/test_f.py::test_one"],
        ["tests/test_f.py::test_two"],
    ]


@pytest.mark.parametrize(
    "runs",
    [(1, 2), (1, 3), (1, 4)],
    ids=["fails-again-together", "fails-alone-first", "fails-alone-second"],
)
def test_a_test_that_fails_again_keeps_main_red(repo, project, tmp_path, runs):
    project("ADDS", {"tests/test_f.py": fails_on(tmp_path, "f", *runs)})
    project("AFTER", {"a.py": "A = 1\n"})
    out = cirun.deferred(repo, run=True)
    assert out.data["state"] == "failed" and out.exit == 1, out.data
    assert out.data["flaky"] == [] and _outcome(repo, "AFTER") == "partial"


@pytest.mark.parametrize(("limit", "settles"), [(2, True), (1, False), (0, False)])
def test_the_limit_is_the_setting(repo, project, tmp_path, limit, settles):
    project(
        "ADDS",
        {
            "tests/test_f.py": fails_on(tmp_path, "f", 1),
            "tests/test_g.py": fails_on(tmp_path, "g", 1),
        },
    )
    project("AFTER", {"a.py": "A = 1\n"})
    config(repo, f"full_suite_flaky_max = {limit}\n")
    out = cirun.deferred(repo, run=True)
    assert _outcome(repo, "AFTER") == ("passed" if settles else "partial"), out.data
    assert out.data["state"] == ("passed" if settles else "failed")
    if not settles:
        assert "full_suite_flaky_max" in out.reason and "test_f" in out.reason
        assert out.data["flaky"] == []  # not one of them was run twice alone


def test_the_default_limit_is_five_and_an_agent_needs_approval_to_change_it(repo, project):
    from ddflow.config import Config

    assert Config.load(repo).ci.full_suite_flaky_max == 5
    code, _out, err = run_cli(repo, "config", "ci.full_suite_flaky_max", "50", agent="someone")
    assert code != 0 and "approval" in err, err
    assert Config.load(repo).ci.full_suite_flaky_max == 5


def test_main_says_how_the_last_run_ended(repo, project, tmp_path):
    from ddflow.config import Config
    from ddflow.services import mainwatch as MW

    project("ADDS", {"tests/test_f.py": fails_on(tmp_path, "f", 1)})
    cirun.deferred(repo, run=True)
    line = MW.current(repo, Config.load(repo), _load(repo, "")[2]).line()
    assert "last run" in line and "passed" in line and "1 flaky" in line, line
