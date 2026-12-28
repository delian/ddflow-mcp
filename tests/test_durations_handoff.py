"""A lane's ci run leaves its test times for the installed ddflow, which checks them, and its
temporary worktree's pins are checked (Bfe8d5ff2a2).

A gate runs the branch's own ddflow, which writes nothing in the real project (B273df54c32): its
times and the pin check after the scratch merge were lost. The guard is not widened for either.
"""

from __future__ import annotations

import json
import math
import os
import shlex
import sys

import pytest
from lane_isolation_support import _files, _git, _run, lane, made  # noqa: F401 -- fixtures

from ddflow.config import Config
from ddflow.services import durations as D
from ddflow.services import durations_handoff as DH
from ddflow.services.gates import runner as GR
from ddflow.services.gates.defs import GateDef

JUNIT = (
    '<testsuite><testcase classname="tests.test_a" name="test_one" time="1.5"/>'
    '<testcase classname="tests.test_new" name="test_two" time="0.5"/></testsuite>'
)
GOOD = {
    "schema": DH.SCHEMA,
    "throttled": 0.25,
    "cases": [["tests/test_a.py", "tests.test_a.test_one", 1.5]],
}


#: Each time is possible, all of them together are not.
TOO_MUCH = GOOD | {
    "cases": [["tests/test_a.py", f"tests.test_a.t{i}", 55.0] for i in range(40_000)]
}


@pytest.fixture
def project(repo):
    (repo / "tests").mkdir()
    (repo / "tests/test_a.py").write_text("")
    (repo / "tool.py").write_text("")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-qm", "tests")
    return repo


def _collect(project, tmp_path, doc):
    left = tmp_path / "left.json"
    left.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    return DH.collect(
        left, project, Config(), elapsed_s=60.0, record=D.record_cases, version=D.version_at
    )


def test_a_good_file_is_folded_in(project, tmp_path):
    assert "1 test(s)" in _collect(project, tmp_path, GOOD)
    data = D.load(project)
    assert data["files"]["tests/test_a.py"]["s"] == [1.5]
    assert data["tests"]["tests.test_a.test_one"]["t"] == [0.25]


def test_a_file_the_project_does_not_know_is_left_out_and_counted(project, tmp_path):
    more = [
        ["tests/test_new.py", "tests.test_new.test_x", 1.0],
        ["tool.py", "tool.test_y", 1.0],
    ]
    said = _collect(project, tmp_path, GOOD | {"cases": GOOD["cases"] + more})
    assert "1 test(s)" in said and "2 left out" in said
    assert list(D.load(project)["files"]) == ["tests/test_a.py"]


def _case(*change):
    row = list(GOOD["cases"][0])
    for at, value in change:
        row[at] = value
    return GOOD | {"cases": [*GOOD["cases"], row]}


@pytest.mark.parametrize(
    "doc",
    [
        "",
        "not json",
        "[]",
        json.dumps(GOOD | {"schema": "other"}),
        json.dumps(GOOD | {"extra": 1}),
        json.dumps(GOOD | {"cases": {}}),
        json.dumps(GOOD | {"cases": [["tests/test_a.py", "x"]]}),
        json.dumps(GOOD | {"throttled": 1.5}),
        json.dumps(GOOD | {"throttled": True}),
        json.dumps(_case((2, -1.0))),
        json.dumps(_case((2, True))),
        json.dumps(_case((2, "1.5"))),
        json.dumps(_case((2, math.nan))),
        json.dumps(_case((2, math.inf))),
        json.dumps(_case((2, 1e12))),
        json.dumps(_case((1, "tests.test_b.test_one"))),
        json.dumps(_case((1, "tests.test_a.test_one\n"))),
        json.dumps(_case((2, 10**400))),
        json.dumps(GOOD | {"throttled": 10**400}),
        json.dumps(TOO_MUCH),
        json.dumps(_case((1, 7))),
        json.dumps(_case((0, "../../etc/x.py"))),
        "[" * 200_000,
    ],
)
def test_one_wrong_value_refuses_the_whole_file(project, tmp_path, doc):
    assert _collect(project, tmp_path, GOOD).startswith("recorded")
    before = D.path(project).read_bytes()
    assert _collect(project, tmp_path, doc).startswith("not recorded")
    assert D.path(project).read_bytes() == before


def test_a_file_that_is_too_large_is_not_read(project, tmp_path):
    cfg = Config()
    cfg.suites.durations_max_mb = 0.0001
    left = tmp_path / "left.json"
    left.write_text(json.dumps(GOOD) + " " * 200)
    assert "larger" in DH.collect(
        left, project, cfg, elapsed_s=60.0, record=D.record_cases, version=D.version_at
    )
    assert not D.path(project).exists()


def test_a_file_that_grows_after_it_was_judged_is_not_read_whole(project, tmp_path, monkeypatch):
    """The cap holds for the bytes that are read, not for a size seen before."""
    cfg = Config()
    cfg.suites.durations_max_mb = 0.0005
    left = tmp_path / "left.json"
    left.write_text(json.dumps(GOOD))
    asked = []
    real = DH.read_regular_file_nofollow

    def grown(path, *, limit):
        path.write_text(json.dumps(GOOD) + " " * 5000)
        asked.append(len(got := real(path, limit=limit)))
        return got

    monkeypatch.setattr(DH, "read_regular_file_nofollow", grown)
    said = DH.collect(
        left, project, cfg, elapsed_s=60.0, record=D.record_cases, version=D.version_at
    )
    assert "larger" in said and asked == [int(0.0005 * 1024 * 1024) + 1]


def test_a_file_that_cannot_be_looked_at_is_not_nothing(project, tmp_path):
    """The command may have closed its own folder; the gate goes on and says so."""
    shut = tmp_path / "shut"
    shut.mkdir()
    (shut / "left.json").write_text(json.dumps(GOOD))
    shut.chmod(0)
    try:
        if os.access(shut, os.X_OK):
            pytest.skip("this user may look into any folder")
        said = DH.collect(
            shut / "left.json",
            project,
            Config(),
            elapsed_s=60.0,
            record=D.record_cases,
            version=D.version_at,
        )
    finally:
        shut.chmod(0o700)
    assert said.startswith("not recorded")


def test_only_a_plain_file_is_read(project, tmp_path):
    real, link, pipe = tmp_path / "real.json", tmp_path / "link.json", tmp_path / "pipe.json"
    real.write_text(json.dumps(GOOD))
    link.symlink_to(real)
    os.mkfifo(pipe)  # reading it would wait for ever
    for left in (link, pipe, tmp_path):
        assert DH.collect(
            left, project, Config(), elapsed_s=60.0, record=D.record_cases, version=D.version_at
        ).startswith("not recorded")
    assert (
        DH.collect(
            tmp_path / "none.json",
            project,
            Config(),
            elapsed_s=60.0,
            record=D.record_cases,
            version=D.version_at,
        )
        == ""
    )


def test_the_gate_folds_in_what_its_command_left(project):
    code = f"import os; open(os.environ[{DH.ENV_VAR!r}], 'w').write({json.dumps(GOOD)!r})"
    # the gate's own environment cannot send the times elsewhere
    gate = GateDef(
        id="ci",
        title="ci",
        env={DH.ENV_VAR: "/nonexistent/x"},
        command=f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}",
    )
    outcome, ev = GR.run_command_gate(gate, project)
    assert outcome == "passed", ev
    assert ev["durations"].startswith("recorded")
    assert D.load(project)["files"]["tests/test_a.py"]["s"] == [1.5]


def test_nothing_is_recorded_where_recording_is_off(project):
    """The project's own setting counts, not the branch's."""
    cfg = Config()
    cfg.suites.record_durations = False
    code = f"import os; open(os.environ[{DH.ENV_VAR!r}], 'w').write({json.dumps(GOOD)!r})"
    gate = GateDef(id="ci", command=f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}")
    outcome, ev = GR.run_command_gate(gate, project, cfg=cfg)
    assert outcome == "passed" and "durations" not in ev
    assert not D.path(project).exists()


def test_what_was_there_and_is_gone_is_not_nothing(project, tmp_path, monkeypatch):
    real = DH._read
    monkeypatch.setattr(DH, "_read", lambda left, *a: (left.unlink(), real(left, *a))[1])
    assert _collect(project, tmp_path, GOOD).startswith("not recorded")


def test_a_gate_that_leaves_nothing_says_nothing(project):
    gate = GateDef(id="lint", title="lint", command="true")
    assert "durations" not in GR.run_command_gate(gate, project)[1]


# -- the branch's side: the lane's own ddflow, in a worktree of ddflow --------------------------

RECORD = (
    "from ddflow.services import durations as D; from ddflow.config import Config; "
    f"print(D.record_junit(P, {JUNIT!r}, gate='ci', cfg=Config())['status'])"
)


def test_the_lanes_run_leaves_its_times_and_writes_nothing_in_the_project(lane):  # noqa: F811
    primary, _tree, mine = lane
    before = _files(primary)
    left = mine / "left.json"
    assert _run(lane, RECORD, **{DH.ENV_VAR: str(left)}).splitlines() == ["handed over", "done"]
    assert _files(primary) == before
    assert json.loads(left.read_text())["cases"][0] == [
        "tests/test_a.py",
        "tests.test_a.test_one",
        1.5,
    ]


def test_outside_a_gate_the_lanes_run_says_that_nothing_was_recorded(lane, monkeypatch):  # noqa: F811
    primary, _tree, mine = lane
    # This suite runs in a gate itself, whose file must not get this run's times (B6b7b0d8050).
    gates_own = mine / "the-gates-own.json"
    monkeypatch.setenv(DH.ENV_VAR, str(gates_own))
    before = _files(primary)
    code = RECORD.replace("['status']", "['reason']")
    assert "a gate records them" in _run(lane, code, **{DH.ENV_VAR: ""})
    assert _files(primary) == before and not gates_own.exists()
