"""The paths of a decision and of a lesson are read by the one glob reader (B4a4eef7915).

`decision add --globs '["a.py", "b/**"]'` was split on its commas and stored as `["a.py"` and
`"b/**"]`. A glob that starts with a bracket overlaps every path, so the decision was shown for
every item of the project; a lesson's pattern was scanned in no file at all and read as clean.
"""

from __future__ import annotations

import pytest
from conftest import run_cli
from helpers import git as _git

from ddflow.api import decisions as D
from ddflow.api.knowledge import lessons as LS
from ddflow.core import globs as G
from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

ARRAY = '["src/a.py", "lib/**"]'
PATHS = ["src/a.py", "lib/**"]
BROKEN = ['["src/a.py"', '"lib/**"]']


@pytest.fixture
def project(repo):
    assert run_cli(repo, "init")[0] == 0
    return repo


def _state(repo):
    return fold(EventLog(repo).read_all(), strict=False)


def _decide(repo, globs):
    return D.decision_add(repo, D.Draft(title="t", decision="use x", globs=globs, id="D-x"))


@pytest.mark.parametrize("given", [ARRAY, "src/a.py, lib/**"], ids=["json-array", "comma-list"])
def test_a_decisions_paths_are_the_paths_given(project, given):
    out = _decide(project, given)
    assert out.exit == 0, out.reason
    st = _state(project)
    assert st.decisions["D-x"].globs == PATHS
    assert [d.id for d in D.governing(st, ["src/a.py"])[0]] == ["D-x"]
    assert not any(D.governing(st, ["totally/unrelated.txt"]))


def test_the_command_line_reads_the_array_too(project):
    code, out, err = run_cli(
        project, "decision", "add", "--title", "t", "--decision", "use x", "--globs", ARRAY
    )
    assert code == 0, out + err
    assert [d.globs for d in _state(project).decisions.values()] == [PATHS]


def test_a_lessons_pattern_is_scanned_in_the_paths_given(project):
    for name in ("src/a.py", "lib/b.py", "other.py"):
        (project / name).parent.mkdir(exist_ok=True)
        (project / name).write_text("bad()\n")
    _git(project, "add", "-A")  # the scan reads tracked files
    draft = LS.LessonDraft(title="no bad()", rule="r", pattern=r"bad\(\)", globs=ARRAY)
    out = LS.lesson_add(project, draft)
    assert out.exit == 0, out.reason
    (lesson,) = _state(project).lessons.values()
    assert lesson.globs == PATHS
    assert sorted(s.split(":")[0] for s in lesson.sites) == ["lib/b.py", "src/a.py"], lesson.sites


@pytest.mark.parametrize("broken", ['["src/a.py"', '"src/a.py"', "src/[ab.py"])
def test_what_cannot_be_a_path_is_refused_and_nothing_is_recorded(project, broken):
    before = len(EventLog(project).read_all())
    decided = _decide(project, broken)
    learned = LS.lesson_add(project, LS.LessonDraft(title="t", rule="r", pattern="x", globs=broken))
    for out in (decided, learned):
        assert out.exit != 0 and "cannot be paths" in out.reason, out.reason
    assert len(EventLog(project).read_all()) == before


@pytest.mark.parametrize("kind", ["decision.recorded", "lesson.recorded"])
def test_a_record_already_stored_in_pieces_reads_as_the_paths_it_meant(kind):
    data = {"title": "t", "decision": "d", "rule": "r", "globs": BROKEN}
    st = fold([Event(kind=kind, subject="X", data=data, agent="a", ts="2026-11-08T00:00:00Z")])
    kept = st.decisions["X"] if kind.startswith("decision") else st.lessons["X"]
    assert kept.globs == PATHS


@pytest.mark.parametrize(
    "globs",
    [PATHS, [], ["[ab].py"], ["src/[ab]/x.py", "y"], ["[a", "b]"], ['["a"', "b"], ['["a"', "3]"]],
)
def test_mending_leaves_everything_else_alone(globs):
    assert G.mended(globs) == globs
