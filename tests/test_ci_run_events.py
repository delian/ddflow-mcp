"""CL-run-events: a ci run records WHAT it tested and WHERE it started, and an auto-filed
post-merge bug carries its owner item.

Before: a whole-suite run recorded neither the main sha it started from nor the tree it tested,
so a red run could not be told from a stale base or a moved tree (the 2026-11 canary research:
229 whole-suite runs, 4 passed); and the 13 `Bci-*` bugs the post-merge check filed carried no
owner item. All additions are new fields (old events lack them and still fold).
"""

# ruff: noqa: F811  (fixtures imported from test_ci_selected_scope / test_ci_main_check)
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git as _git
from helpers import state as _state
from test_ci_selected_scope import _branch, _write, project, stubs  # noqa: F401

from ddflow.api import ci as A
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import ci as CI
from ddflow.services import ci_marker as CM


def _run(project, **kw):
    return CI.run(project, Config.load(project), base="main", for_item=True, **kw)


def test_a_whole_suite_run_records_the_base_it_started_from_and_the_tree_it_tested(project, stubs):
    main = _git(project, "rev-parse", "main")
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    head = _git(project, "rev-parse", "HEAD")
    res = _run(project, full=True)
    assert res.ok, res.reason
    run = res.run
    assert run["scope"] == "full" and run["base_sha"] == main
    # main is an ancestor of the branch: nothing to merge, the tree tested IS the branch's
    assert run["tested_sha"] == head and run["tree"] == _git(
        project, "rev-parse", f"{head}^{{tree}}"
    )
    assert res.as_data()["run"] == run, "the run record travels with the result"


def test_a_base_that_moved_is_in_the_tested_commit_and_the_tree_is_the_merged_one(project, stubs):
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    _git(project, "switch", "-q", "main")
    _write(project, {"pkg/other.py": "B = 2\n"})  # main moves on, touching another file
    main = _git(project, "rev-parse", "main")
    _git(project, "switch", "-q", "work")
    branch = _git(project, "rev-parse", "HEAD")
    res = _run(project, full=True)
    assert res.ok, res.reason
    run = res.run
    assert run["base_sha"] == main and run["tested_sha"] not in (branch, main)
    parents = _git(project, "rev-list", "--parents", "-n", "1", run["tested_sha"]).split()[1:]
    assert parents == [branch, main], "the tested commit is the branch merged with that base"
    assert run["tree"] == _git(project, "rev-parse", f"{run['tested_sha']}^{{tree}}")


def test_a_selected_run_says_so_and_a_command_run_says_that(project, stubs):
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    assert _run(project).run["scope"] == "selected"
    named = CI.run(project, Config.load(project), base="main", command="true")
    assert named.run["scope"] == "command" and named.run["base_sha"]


def test_a_run_that_never_got_a_tree_records_no_tested_commit(project, stubs):
    res = CI.run(project, Config.load(project), ref="no-such-ref", base="main", for_item=True)
    assert not res.ok and "tested_sha" not in res.run and "tree" not in res.run


def test_the_run_record_has_a_marker_line_the_gate_reads_back():
    run = {"base_sha": "a" * 40, "tested_sha": "b" * 40, "tree": "c" * 40, "scope": "full"}
    out = "noise\n" + CM.run_line(run) + "\nmore\n"
    assert CM.parse_run(out) == run
    assert CM.parse_run("no marker here") == {} and CM.parse_run("ddflow-ci-run {bad") == {}


def test_a_hand_recorded_gate_carries_the_run_record_only_from_a_ci_run(project, stubs):
    """An explicitly targeted full ci run records the item gate (B89934eea50)."""
    run_cli(project, "task", "add", "T1", "--title", "t", "--globs", "pkg/mod.py")
    code, out, err = run_cli(project, "--json", "claim", "T1")
    assert code == 0, out + err
    wt = json.loads(out)["worktree"]
    (Path(wt) / "pkg" / "mod.py").write_text("A = 3\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "work")
    code, out, err = run_cli(project, "--json", "ci", "run", "--ref", "T1", "--full", agent="t1")
    assert code == 0, out + err
    gate = _state(project).items["T1"].gates["ci"]
    ev = gate.evidence["ci_run"]
    assert ev["scope"] == "full" and ev["base_sha"] and ev["tested_sha"] and ev["tree"], ev
    assert json.loads(out)["run"] == ev


def test_an_implicit_full_integration_run_does_not_overwrite_the_item_gate():
    from ddflow.api import cirun as A

    assert A._should_record_item_gate("T1", "", False, True, False) is False
    assert A._should_record_item_gate("T1", "", False, True, True) is True


def test_mcp_ci_tool_keeps_an_implicit_held_item_full_run_implicit(monkeypatch, tmp_path):
    from ddflow.api import cirun as A
    from ddflow.core.outcome import Outcome

    monkeypatch.setattr(A, "held_item", lambda *_args: "T1")
    seen = {}

    def fake_run(repo, **kw):
        seen.update(kw)
        return Outcome(kind="ci.run", data={})

    monkeypatch.setattr(A, "run", fake_run)
    A.ci_tool(tmp_path, action="run", ref="", full=True, agent="t1")
    assert seen["ref"] == "T1"
    assert seen["record_full"] is False


# -- the after-merge record and its bugs --------------------------------------------------


@pytest.fixture
def fake_precommit(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pc = bin_dir / "pre-commit"
    pc.write_text(
        "#!/bin/sh\n"
        "if [ -e BAD.txt ]; then echo 'ruff check.....................Failed'; "
        "echo 'E501 line too long in pkg/mod.py'; exit 1; fi\n"
        "echo 'ruff check.....................Passed'\n"
    )
    pc.chmod(pc.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def _merged_project(repo, *, bad=False):
    """A project where T1 landed on main (so the log holds its `worktree.merged`); returns the
    sha main points at after the landing."""
    run_cli(repo, "init")
    (repo / ".pre-commit-config.yaml").write_text("repos: []\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "adopt")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "w.txt")
    code, out, err = run_cli(repo, "--json", "claim", "T1")
    assert code == 0, out + err
    wt = json.loads(out)["worktree"]
    (Path(wt) / "w.txt").write_text("w\n")
    if bad:
        (Path(wt) / "BAD.txt").write_text("x\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "work")
    code, out, err = run_cli(repo, "--json", "merge", "T1")
    assert code == 0, out + err
    return json.loads(out)["sha"]  # what the landing moved main to (events commits follow it)


def test_the_after_merge_result_event_carries_the_tested_commit(repo, fake_precommit):
    landed = _merged_project(repo)
    A.check_after_merge(repo, sha=landed, item="T1")
    last = [e for e in EventLog(repo).read_all() if e.kind == "ci.result"][-1]
    assert last.data["stage"] == "merge" and last.data["status"] == "passed"
    assert last.data["tested_sha"] and last.data["tree"] and last.data["base_sha"]
    assert last.data["scope"] in ("command", "full")


def test_a_ci_result_event_written_before_the_fields_existed_still_folds(repo):
    run_cli(repo, "init")
    log = EventLog(repo)
    log.append(
        "ci.result",
        "ci",
        {"stage": "merge", "status": "passed", "ok": True, "sha": "abc", "checks": []},
    )
    log.append(
        "ci.result", "ci",
        {"stage": "merge", "status": "passed", "ok": True, "sha": "def", "checks": [],
         "base_sha": "b" * 40, "tested_sha": "c" * 40, "tree": "d" * 40, "scope": "full"},
    )  # fmt: skip
    old, new = fold(log.read_all(), strict=False).ci_results[-2:]
    assert old["sha"] == "abc" and old["tested_sha"] == ""
    assert new["tested_sha"] == "c" * 40 and new["tree"] == "d" * 40 and new["scope"] == "full"


def test_the_failing_post_merge_check_files_a_bug_owned_by_the_item_that_landed(
    repo, fake_precommit
):
    landed = _merged_project(repo, bad=True)  # the merge verb ran the check and filed the bug
    bug = _state(repo).bugs[CI.bug_id("ruff check")]
    assert bug.item == "T1", "the bug names the item whose merge broke main"
    assert landed[:12] in bug.found_evidence and "E501 line too long" in bug.found_evidence
    assert len(bug.found_evidence) < 1500, "a bounded failing-check tail, not the whole log"


def test_the_owner_is_found_from_the_merge_range_when_no_item_is_named(repo, fake_precommit):
    landed = _merged_project(repo, bad=True)  # the merge verb filed the bug against T1
    first = CI.bug_id("ruff check")
    EventLog(repo).append("bug.fixed", first, {"sha": landed})  # closed; main is still red
    out = A.check_after_merge(repo, sha=landed)  # no item: a later run on main (the canary)
    assert out["bugs"] == [f"{first}-{landed[:7]}"], out
    again = _state(repo).bugs[out["bugs"][0]]
    assert again.item == "T1" and landed[:12] in again.found_evidence


def test_owner_of_names_the_landing_that_holds_a_commit_and_none_for_a_stranger(repo):
    from ddflow.services.ci import owner as OW

    landed = _merged_project(repo)
    events = EventLog(repo).read_all()
    assert OW.owner_of(repo, events, landed) == ("T1", landed)
    assert OW.owner_of(repo, events, "f" * 40) == ("", "")
    assert OW.owner_of(repo, events, "") == ("", "")
    first_parent = _git(repo, "rev-parse", f"{landed}^")
    assert OW.owner_of(repo, events, first_parent)[0] == "", (
        "a commit before the landing is not its"
    )
    assert len(OW.tail("x" * 5000)) <= OW.TAIL_CHARS + 3
