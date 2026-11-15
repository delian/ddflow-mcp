"""Baseline-red probes for tests the branch has and the base lacks, and runs that reach nothing (split from test_gate_baseline_red.py)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from gate_baseline_red_support import ID, NEW, _measure, _project


def _branch_only_project(repo: Path) -> None:
    """`_project` whose fake pytest refuses a path the tree lacks, as pytest does, and whose gate
    command names a test file only the branch has (the unit_tests scope narrows it to that)."""
    _project(repo)
    script = repo / "bin" / "pytest"
    guard = (
        '#!/bin/sh\nfor a in "$@"; do case "$a" in *.py) if [ ! -e "$a" ]; then\n'
        '  echo "ERROR: file or directory not found: $a"; echo "no tests ran in 0.1s"; exit 4\n'
        "fi;; esac; done\n"
    )
    script.write_text(script.read_text().replace("#!/bin/sh\n", guard, 1))
    (repo / ".ddflow" / "gates.toml").write_text(
        '[gate.unit_tests]\ncommand = "./bin/pytest -q tests/test_x.py tests/test_new.py"\n'
        'cwd = "repo"\n'
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "narrowed"], check=True)
    (repo / "tests" / "test_new.py").write_text("def test_b():\n    pass\n")


def test_a_test_file_only_the_branch_has_does_not_abort_the_probe(repo) -> None:
    """The bug itself: the command names `tests/test_new.py`, the base has no such file, pytest
    aborted having run nothing, and the failure the base shows too read as new."""
    _branch_only_project(repo)
    _code, out, _e = run_cli(repo, "--json", "gate", "run", "T1", "unit_tests", agent="worker")
    body = json.loads(out)
    assert body["outcome"] == "partial", body
    base = body["evidence"]["baseline"]
    assert base["red"] is True and base["still_failing"] == [ID]
    assert "tests/test_new.py" not in base["command"]


def test_run_command_drops_a_test_path_the_tree_lacks_but_keeps_an_option_value(repo) -> None:
    from ddflow.services import testselect as TS

    got = TS.run_command("pytest -q --ignore tests/test_gone.py tests/test_gone.py", [ID], repo)
    assert got.split().count("tests/test_gone.py") == 1
    assert "--ignore tests/test_gone.py" in got


@pytest.mark.parametrize(
    "result",
    [
        ("failed", {"exit": 5, "summary": ["no tests ran in 0.1s"]}),
        ("failed", {"exit": 4, "summary": ["no tests ran in 0.1s"]}),
        ("passed", {"exit": 0, "summary": ["no tests ran in 0.1s"]}),
        ("passed", {"exit": 0, "summary": ["2 deselected in 0.1s"]}),
        ("unavailable", {"reason": "the suite lock stayed taken"}),
    ],
    ids=["exit5", "exit4", "exit0-no-tests", "exit0-deselected", "unavailable"],
)
def test_a_probe_that_ran_nothing_is_unavailable_never_new_never_passed(repo, result) -> None:
    _project(repo)
    outcome, why, ev = _measure(repo, [ID], lambda g, where=None: result, ttl_s=3600)
    assert outcome == "unavailable", why
    assert "new failure" not in why and ID in why
    found = ev["baseline"]
    assert found["red"] is False and found["unmeasured"] == [ID]
    assert "new_failures" not in found and found["still_failing"] == []
    from ddflow.services.gates import baseline as BL

    assert BL.cache_load(repo, found["base_sha"], 3600, None, "pytest -q tests/") == {}


def test_a_base_that_cannot_be_checked_out_is_unavailable_too(repo, monkeypatch) -> None:
    from ddflow.services.gates import baseline_red as BR

    _project(repo)
    monkeypatch.setattr(BR.W, "rev", lambda *a: "")
    outcome, why, ev = _measure(repo, [ID], lambda g, where=None: ("failed", {}))
    assert outcome == "unavailable" and "new failure" not in why
    assert ev["baseline"]["unmeasured"] == [ID]


def test_a_failing_test_in_a_file_the_base_lacks_is_new_without_running_it(repo) -> None:
    """Not unmeasured: a test whose file the base lacks cannot fail there, so this stays FAILED
    (and the ids beside it are still measured)."""
    _project(repo)
    (repo / "tests" / "test_new.py").write_text("def test_b():\n    pass\n")
    only = "tests/test_new.py::test_b"
    calls: list[str] = []

    def run(g, where=None):
        calls.append(g.command)
        return "failed", {"exit": 1, "failed_tests": [ID], "summary": ["1 failed in 0.1s"]}

    outcome, why, ev = _measure(repo, [ID, only], run)
    assert outcome == "failed" and only in why and ID not in why
    assert ev["baseline"]["new_failures"] == [only] and ev["baseline"]["still_failing"] == [ID]
    assert not any("test_new.py" in c for c in calls)
    calls.clear()
    outcome, why, ev = _measure(repo, [only], run)  # nothing to run, and still measured
    assert outcome == "failed" and ev["baseline"]["new_failures"] == [only] and not calls


def test_a_file_at_neither_root_is_left_to_pytest_to_name(repo) -> None:
    """`cd app && pytest`: ids are relative to `app/`, at neither root, so absence proves nothing
    there; pytest saying it cannot find one does."""
    _project(repo)
    far = "tests/test_far.py::test_c"
    calls: list[str] = []

    def run(g, where=None):
        calls.append(g.command)
        if far in g.command:
            return "failed", {"exit": 4, "tail": f"ERROR: file or directory not found: {far}\n"}
        return "failed", {"exit": 1, "failed_tests": [ID], "summary": ["1 failed in 0.1s"]}

    outcome, _why, ev = _measure(repo, [ID, far], run)
    assert far in calls[0] and outcome == "failed"
    assert ev["baseline"]["new_failures"] == [far] and ev["baseline"]["still_failing"] == [ID]


def _xdist_base(repo: Path, missing: list[str], *, says_which: bool = True, red: str = ID):
    """A base run the way pytest-xdist answers an unknown node id: exit 5 and no word of which
    one, while a serial run (`-n 0`) names it and runs nothing. ``missing`` are `(id, the name
    pytest prints)` pairs; without them ``red`` fails."""
    calls: list[str] = []

    def run(g, where=None):
        calls.append(g.command)
        if not any(i in g.command for i, _n in missing):
            return "failed", {"exit": 1, "failed_tests": [red], "summary": ["1 failed in 0.1s"]}
        if g.command.endswith("-n 0") and says_which:
            lines = [f"ERROR: not found: {repo}/{n}\n(no match in any)" for _i, n in missing]
            return "failed", {"exit": 4, "tail": "\n".join(lines)}
        return "failed", {"exit": 5, "summary": ["no tests ran in 0.1s"]}

    return run, calls


def test_a_test_only_the_branch_has_in_a_file_the_base_has_is_new_not_unavailable(repo) -> None:
    """One unknown node id aborts the whole chunk, and under xdist nothing says which: the serial
    run names it, and the rest are measured. A real new failure must stay FAILED."""
    _project(repo)
    run, calls = _xdist_base(repo, [(NEW, NEW)])
    outcome, why, ev = _measure(repo, [ID, NEW], run)
    assert outcome == "failed" and NEW in why and ID not in why, why
    found = ev["baseline"]
    assert found["new_failures"] == [NEW] and found["still_failing"] == [ID]
    assert not found["unmeasured"] and len(calls) == 3


def test_a_lone_test_only_the_branch_has_is_new(repo) -> None:
    _project(repo)
    run, _calls = _xdist_base(repo, [(NEW, NEW)])
    outcome, why, _ev = _measure(repo, [NEW], run)
    assert outcome == "failed" and NEW in why


def test_an_abort_that_names_no_test_leaves_every_id_unmeasured(repo) -> None:
    """Exit 4 is also a broken conftest: only pytest naming the id says it is missing."""
    _project(repo)
    run, _calls = _xdist_base(repo, [(NEW, NEW)], says_which=False)
    outcome, _why, ev = _measure(repo, [ID, NEW], run)
    assert outcome == "unavailable"
    assert sorted(ev["baseline"]["unmeasured"]) == sorted([ID, NEW])


def test_params_pytest_cannot_tell_apart_are_asked_about_one_by_one(repo) -> None:
    """pytest prints `test_p` for `test_p[9]`: with two params of it failing either may be the one
    the base has, so each runs alone. Neither is called new on that line's word."""
    _project(repo)
    one, two = "tests/test_x.py::test_p[1]", "tests/test_x.py::test_p[9]"
    run, _calls = _xdist_base(repo, [(two, "tests/test_x.py::test_p")], red=one)
    outcome, why, ev = _measure(repo, [one, two], run)
    assert outcome == "failed" and two in why and one not in why, why
    found = ev["baseline"]
    assert found["new_failures"] == [two] and found["still_failing"] == [one]


def test_a_param_is_stripped_from_the_test_name_and_never_from_the_path() -> None:
    from ddflow.services.gates import baseline_red as BR

    assert BR._PARAM.sub(r"\1", "tests[1]/t.py::C::test_x[a[0]]") == "tests[1]/t.py::C::test_x"
    assert BR._PARAM.sub(r"\1", "tests[1]/t.py::test_x") == "tests[1]/t.py::test_x"


def test_some_measured_new_with_some_unmeasured_stays_failed_and_says_both(repo) -> None:
    from ddflow.services.gates import baseline_red as BR

    _project(repo)
    ids = [f"tests/test_x.py::test_{i}" for i in range(BR.CHUNK + 1)]

    def run(g, where=None):
        if ids[-1] in g.command:
            return "failed", {"exit": 5, "summary": ["no tests ran in 0.1s"]}
        return "passed", {"exit": 0, "summary": [f"{BR.CHUNK} passed in 0.1s"]}

    outcome, why, ev = _measure(repo, ids, run)
    assert outcome == "failed" and "1 more could not be measured" in why
    assert ev["baseline"]["unmeasured"] == [ids[-1]]
    assert ev["baseline"]["new_failures"] == ids[: BR.SHOWN * 4] and ids[0] in why


def test_a_run_cut_short_answers_only_when_it_reached_every_id(repo) -> None:
    """Exit 2 is a collection error and an interrupt alike: a pass it counted for the one id asked
    is a measurement, and one it did not reach (or a file that never collected) is not."""
    _project(repo)
    two = "tests/test_x.py::test_b"

    def cut(summary):
        return lambda g, where=None: ("failed", {"exit": 2, "summary": [summary]})

    outcome, _why, ev = _measure(repo, [ID], cut("1 passed in 0.1s"))
    assert outcome == "failed" and ev["baseline"]["new_failures"] == [ID]
    outcome, _why, ev = _measure(repo, [ID, two], cut("1 passed in 0.1s"))
    assert outcome == "unavailable" and ev["baseline"]["unmeasured"] == [ID, two]
    outcome, _why, ev = _measure(repo, [ID], cut("1 error in 0.1s"))
    assert outcome == "unavailable" and ev["baseline"]["unmeasured"] == [ID]


@pytest.mark.parametrize(
    "result",
    [
        ("passed", {"exit": 0, "summary": ["1 passed, 1 deselected in 0.1s"]}),
        (
            "failed",
            {"exit": 1, "failed_tests": [ID], "summary": ["1 failed, 1 deselected in 0.1s"]},
        ),
    ],
    ids=["pass", "fail"],
)
def test_a_run_that_reached_fewer_ids_than_asked_says_nothing_of_the_rest(repo, result) -> None:
    """A kept `-k` deselects: the id it never ran is not one that passes on the base."""
    _project(repo)
    two = "tests/test_x.py::test_b"
    outcome, why, ev = _measure(repo, [ID, two], lambda g, where=None: result)
    assert outcome == "unavailable" and "new failure" not in why
    assert ev["baseline"]["unmeasured"] == [ID, two]
