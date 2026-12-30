"""`ddflow report ITEM`: the fixed completion report, read back from the log (DX-agent-report).

Every fact a subagent used to retell in its last message -- shas, regression tests and whether
`complete` verified them, per-gate outcome with reviewer model and family, gates recorded by
hand, overrides, what was filed, what is open and what was not done -- is asserted here from
the log, so the report cannot drift from the record."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _cli_helpers
from _cli_helpers import run_cli_each
from conftest import pass_pipeline, run_cli
from helpers import git as _git

from ddflow.services import agent_brief as AB
from ddflow.services import report_render as RT

TEST_FILE = "def test_a():\n    pass\n"


def _all_ok(repo, *calls: list[str]) -> list[str]:
    """The stdout of each CLI call, all made in one process; every one must succeed."""
    got = run_cli_each(repo, list(calls))
    for argv, (code, out, err) in zip(calls, got, strict=True):
        assert code == 0, f"{argv}: {out}{err}"
    return [out for _, out, _ in got]


def _land(repo, late: bool = False, main_moves: bool = False):
    """T1: worked in its worktree, every gate passed (the reviewers by a cross-family model),
    merged and completed, with a bug filed against it."""
    _all_ok(repo, ["init"])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    *_, claimed = _all_ok(
        repo,
        ["task", "add", "T1", "--title", "Widen the widget", "--globs", "a.py"],
        ["bug", "found", "--id", "BX1", "--summary", "found on the way", "--item", "T1"],
        ["--json", "claim", "T1"],
    )
    tree = Path(json.loads(claimed)["worktree"])
    (tree / "a.py").write_text("a = 1\n")
    _git(tree, "add", "a.py")
    _git(tree, "commit", "-qm", "widen")
    pass_pipeline(repo, "T1", omit=("merge",))
    if late:  # work after the gates passed: they describe an earlier tree
        (tree / "b.py").write_text("b = 2\n")
        _git(tree, "add", "b.py")
        _git(tree, "commit", "-qm", "late")
        # merge refuses a stale ci/unit_tests outcome (Bd6e420f545), so those two run again on
        # the late head; the review gates keep describing the earlier tree, which merge
        # refuses too by default (B978b46ac45): this project checks the command gates only
        again = (
            ["gate", "record", "T1", gate, "--outcome", "passed", "--evidence", gate]
            for gate in ("ci", "unit_tests")
        )
        _all_ok(repo, ["config", "merge.fresh_gates", '["ci", "unit_tests"]'], *again)
    if main_moves:  # the base gains a file the item never touched, after the gates passed
        (repo / "other.py").write_text("o = 1\n")
        _git(repo, "add", "other.py")
        _git(repo, "commit", "-qm", "unrelated work on main")
    model = ["--model", "claude-opus-5"]
    _all_ok(repo, ["merge", "T1", *model], ["complete", "T1", *model])
    return repo


@pytest.fixture(scope="module")
def landed_template(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("landed") / "proj"


@pytest.fixture
def done(repo, landed_template):
    """The landed repository, made once per worker and copied for each later test, which still
    gets a tree of its own (B62467afd47: every test made its own, about 90 s of CPU each)."""
    return _landed_copy(repo, landed_template)


#: The most CLI processes `_land` may start: three of its own, and `pass_pipeline`'s one for the
#: gate list and one for each of the ten gates. A start for each command made it 16.
LAND_STARTS = 14


def _starts_file(template: Path) -> Path:
    return template.with_name("starts.json")


def _landed_copy(repo: Path, template: Path) -> Path:
    if template.is_dir():
        shutil.rmtree(repo)
        shutil.copytree(template, repo, symlinks=True)
        return repo
    starts: list[str] = []
    real = _cli_helpers._python

    def counted(root, args, said, stdin=None):
        starts.append(said)
        return real(root, args, said, stdin)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_cli_helpers, "_python", counted)
        _land(repo)
    shutil.copytree(repo, template, symlinks=True)
    _starts_file(template).write_text(json.dumps(starts))
    return repo


def report(repo, *argv):
    code, out, err = run_cli(repo, "report", "T1", *argv)
    assert code == 0, out + err
    return out


def test_the_report_names_the_item_the_landing_and_every_gate(done):
    out = report(done)
    assert "# Report: T1 — Widen the widget" in out
    assert "## Landing" in out and "## Gates" in out and "## Not done" in out
    assert "merged " in out and "commits " in out
    for gate in ("research", "implement", "rubber_duck", "critic", "merge"):
        assert f"- {gate}: passed" in out, gate


def test_landing_the_project_starts_few_processes(done, landed_template):
    """B62467afd47: the setup's CLI starts were most of the 420 s it passed on a busy host."""
    starts = json.loads(_starts_file(landed_template).read_text())
    assert 0 < len(starts) <= LAND_STARTS, starts


def test_the_project_is_landed_once_and_each_test_gets_its_own_copy(tmp_path, monkeypatch):
    """B62467afd47: every test landed a project of its own."""
    landed: list[Path] = []

    def land(repo):
        landed.append(repo)
        (repo / "a.py").write_text("landed\n")

    monkeypatch.setitem(globals(), "_land", land)
    repos = [tmp_path / name for name in ("one", "two", "three")]
    for repo in repos:
        repo.mkdir()
        _landed_copy(repo, tmp_path / "template")
        assert (repo / "a.py").read_text() == "landed\n"
        (repo / "a.py").write_text("changed by its test\n")  # must not reach the next copy
    assert landed == repos[:1]


def test_a_reviewer_gate_carries_its_model_and_family(done):
    out = report(done)
    line = next(x for x in out.splitlines() if x.startswith("- critic:"))
    assert "gemini-2.5-pro" in line and "family google" in line


def test_gates_recorded_by_hand_are_listed_with_their_evidence(done):
    out = report(done)
    hand = out.split("## Recorded by hand")[1].split("##")[0]
    assert "research: research evidence" in hand and "implement: implement evidence" in hand


def test_the_json_has_the_same_sections(done):
    data = json.loads(run_cli(done, "--json", "report", "T1")[1])
    assert data["item"]["id"] == "T1" and data["item"]["state"] == "done"
    assert {g["gate"] for g in data["gates"]} >= {"research", "critic", "merge"}
    assert data["landing"]["merge_sha"] and data["landing"]["commits"]
    assert [b["id"] for b in data["filed"]["bugs"]] == ["BX1"]
    assert "BX1 (bug, open)" in data["follow_ups"]
    assert data["not_done"] == []


def test_what_was_filed_and_what_is_still_open_are_reported(done):
    out = report(done)
    assert "BX1 (bug, open)" in out.split("## Filed during the item")[1].split("##")[0]
    assert "BX1 (bug, open)" in out.split("## Open follow-ups")[1]


def test_a_skipped_gate_and_its_reason_are_an_override(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    run_cli(repo, "gate", "skip", "T1", "dedupe", "--reason", "nothing to compare")
    out = run_cli(repo, "report", "T1")[1]
    assert "gate dedupe skipped: nothing to compare" in out.split("## Skips and overrides")[1]


def test_an_unfinished_item_lists_what_was_not_done(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    run_cli(repo, "gate", "record", "T1", "research", "--outcome", "failed", "--reason", "x")
    out = run_cli(repo, "report", "T1")[1]
    notdone = out.split("## Not done")[1]
    assert "gate research: failed" in notdone and "gate merge: never recorded" in notdone
    assert "not completed" in notdone and "not merged" in notdone


def test_a_regression_test_override_is_reported_with_its_reason(repo):
    run_cli(repo, "init")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_fix.py").write_text(TEST_FILE)
    run_cli(repo, "bug", "found", "--id", "B1", "--summary", "x")
    test = "tests/test_fix.py::test_a"
    code, out, err = run_cli(
        repo, "bug", "fixed", "B1", "--regression-test", test,
        "--skip-regression-verify", "--verify-reason", "no pre-fix source",
    )  # fmt: skip
    assert code == 0, out + err
    fix = json.loads(run_cli(repo, "--json", "show", "B1")[1]).get("fix_task") or "fix-B1"
    data = json.loads(run_cli(repo, "--json", "report", fix)[1])
    (row,) = data["regression"]["bugs"]
    assert row["bug"] == "B1" and row["tests"] == [test] and row["verified"] == "overridden"
    assert any(
        "--skip-regression-verify" in x and "no pre-fix source" in x for x in data["overrides"]
    )


def test_an_unknown_item_fails(repo):
    run_cli(repo, "init")
    assert run_cli(repo, "report", "NOPE")[0] == 1


def test_a_project_template_replaces_the_layout(done):
    d = done / ".ddflow" / "prompts"
    d.mkdir(parents=True, exist_ok=True)
    (d / "agent_report.md").write_text("<!-- section: header -->\nDONE {{ item }}\n{{ gates }}\n")
    out = report(done)
    assert out.startswith("DONE T1") and "## Landing" not in out


def test_the_shipped_template_has_every_section_the_text_provides():
    text = (Path(RT.__file__).parents[1] / "templates" / "prompts" / "agent_report.md").read_text()
    names = [n for n, _ in AB.split(text)]
    assert names == [
        "header", "landing", "tests", "gates", "by_hand",
        "overrides", "filed", "follow_ups", "not_done",
    ]  # fmt: skip


def test_the_launch_brief_names_this_report_as_the_one_of_the_run(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    out = run_cli(repo, "brief", "--for-agent", "sub-1", "T1")[1]
    assert "ddflow writes the closing report" in out and "`ddflow report T1`" in out


def test_a_gate_that_ran_before_the_last_commit_is_marked_as_an_earlier_tree(repo):
    out = report(_land(repo, late=True))
    assert "ran on an earlier tree" in out.split("## Gates")[1].split("##")[0]


def test_main_moving_in_unrelated_files_is_not_an_earlier_tree(repo):
    out = report(_land(repo, main_moves=True))
    assert "earlier tree" not in out.split("## Gates")[1].split("##")[0]


def test_a_gate_that_ran_on_the_landed_tree_is_not(done):
    assert "earlier tree" not in report(done)


def test_the_report_is_reachable_over_mcp_as_show_with_report(done):
    from ddflow.surfaces.mcp import Server

    reply = Server(done).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_show", "arguments": {"id": "T1", "report": True}},
        }
    )
    body = json.dumps(reply["result"])
    assert "Recorded by hand" in body and "rubber_duck" in body
    assert "truncated" not in body, "the show bound must leave the report whole"


def test_landing_without_listed_commits_prints_no_dangling_count():
    d = {
        "item": {"id": "I", "title": "t", "agent": "a", "state": "done"},
        "landing": {
            "merge_sha": "0123456789abcdef", "base": "main", "branch": "b", "branch_head": "",
            "commits": [], "commits_total": 3, "completed_at": "", "completed_by": "",
        },
        "regression": {"bugs": [], "test_files": []},
        "gates": [], "overrides": [], "filed": {"bugs": [], "tasks": []},
        "follow_ups": [], "not_done": [],
    }  # fmt: skip
    assert "(+3 more)" not in RT.variables(d)["landing"]


def test_show_has_no_dead_report_flag_on_the_cli(done):
    """`ddflow show --report` would parse and be ignored: the CLI has `ddflow report`."""
    assert run_cli(done, "show", "T1", "--report")[0] != 0


def test_the_work_window_falls_back_to_the_first_claim(done):
    from ddflow.infra.log import EventLog
    from ddflow.services import report as R

    events = EventLog(done).read_all()
    start, end = R._window(events, "T1", "someone-else")
    assert start and end and start <= end
    assert R._window(events, "T1", "")[0] == start
