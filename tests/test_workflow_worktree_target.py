"""`ddflow workflow pipeline|gate|drop` and `reviewers ... --shared` write the committed config of the
checkout they run in (B656aa0cd5e), as `ddflow config` does (B542ea15064): from a linked worktree they
changed the primary's file and left the branch with nothing."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import git_quiet

from ddflow import api
from ddflow.config import Config
from ddflow.services import approval as AP
from ddflow.services import review as RV
from ddflow.surfaces import mcp

OK = 0
SEED = "[review]\nmax_rounds = 4\n"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo):
    installed_project(repo)
    _file(repo).write_text(SEED, "utf-8")
    git_quiet(repo, "add", "-f", ".ddflow/config.toml")
    git_quiet(repo, "commit", "-qm", "config")
    return repo


@pytest.fixture
def tree(proj):
    path = proj.parent / "lane"
    git_quiet(proj, "worktree", "add", "-q", "-b", "lane", str(path))
    return path


def _file(root: Path) -> Path:
    return root / ".ddflow" / "config.toml"


def _data(root: Path) -> dict:
    return tomllib.loads(_file(root).read_text("utf-8"))


def _pipeline(root: Path) -> list[str]:
    return _data(root)["gates"]["task_pipeline"]


WRITES = {
    "pipeline": ["workflow", "pipeline", "task", "implement,ci,unit_tests,merge"],
    "gate": ["workflow", "gate", "smoke", "--command", "true", "--into", "task"],
    "drop": ["workflow", "drop", "bug_hunt"],
    "reviewer": ["reviewers", "add", "--preset", "ollama", "--model", "m", "--shared"],
}


@pytest.mark.parametrize("verb", WRITES)
def test_the_checkout_it_runs_in_is_written(proj, tree, verb):
    code, out, err = run_cli(tree, *WRITES[verb])
    assert code == OK, out + err
    assert _file(proj).read_text("utf-8") == SEED, "the primary's file was written"
    assert _file(tree).read_text("utf-8") != SEED
    assert str(_file(tree).resolve()) in out, f"the file written is not named: {out!r}"


@pytest.mark.parametrize("verb", WRITES)
def test_the_primary_still_writes_its_own(proj, tree, verb):
    code, out, err = run_cli(proj, *WRITES[verb])
    assert code == OK, out + err
    assert _file(proj).read_text("utf-8") != SEED
    assert _file(tree).read_text("utf-8") == SEED


def test_a_second_edit_builds_on_the_first_one_of_the_same_checkout(proj, tree):
    """The pipelines are written whole, so they must be read where they are written."""
    for step in (
        WRITES["gate"],
        ["workflow", "gate", "lint", "--command", "true", "--into", "task"],
    ):
        code, out, err = run_cli(tree, *step)
        assert code == OK, out + err
    assert {"smoke", "lint"} <= set(_pipeline(tree))
    assert run_cli(tree, *WRITES["drop"])[0] == OK
    assert {"smoke", "lint"} <= set(_pipeline(tree)) and "bug_hunt" not in _pipeline(tree)


def test_a_gate_only_that_checkout_defines_may_enter_its_pipeline(proj, tree):
    assert run_cli(tree, "workflow", "gate", "smoke", "--command", "true")[0] == OK
    code, out, err = run_cli(tree, "workflow", "gate", "smoke", "--into", "task")
    assert code == OK, out + err
    code, out, err = run_cli(tree, "workflow", "pipeline", "task", "implement,smoke,merge")
    assert code == OK, out + err
    assert _pipeline(tree) == ["implement", "smoke", "merge"]


@pytest.mark.parametrize("how", ["workflow", "config"])
def test_a_gate_that_checkout_does_not_have_enters_no_pipeline_of_it(proj, tree, how):
    """The primary still defines it; the branch, once it lands, does not."""
    gates = proj / ".ddflow" / "gates.toml"
    gates.write_text('[gate.old_check]\ntitle = "Old"\ncommand = "true"\n', "utf-8")
    new = {
        "workflow": ["workflow", "pipeline", "task", "implement,old_check,merge"],
        "config": ["config", "--set", "gates.task_pipeline", "implement,old_check,merge"],
    }[how]
    code, out, err = run_cli(tree, *new)
    assert code != OK and "old_check" in out + err, out + err
    assert _file(tree).read_text("utf-8") == SEED
    # its own gates.toml counts, as the primary's does there
    (tree / ".ddflow" / "gates.toml").write_bytes(gates.read_bytes())
    code, out, err = run_cli(tree, *new)
    assert code == OK, out + err
    assert "old_check" in _pipeline(tree)


@pytest.mark.parametrize("declared", ["primary", "worktree"])
def test_a_human_gate_of_either_checkout_leaves_no_pipeline(proj, tree, declared):
    """Not one that only the branch declares yet, and not the operator's in the primary that a
    branch (an older one, say) does not declare."""
    pipeline = 'task_pipeline = ["implement", "signoff", "merge"]\n'
    seed = f"{SEED}\n[gates]\n{pipeline}"
    _file(tree).write_text(seed, "utf-8")
    where = proj if declared == "primary" else tree
    (where / ".ddflow" / "gates.toml").write_text(
        '[gate.signoff]\ntitle = "Sign-off"\nhuman = true\n', "utf-8"
    )
    for step in (
        ["workflow", "drop", "signoff"],
        ["workflow", "pipeline", "task", "implement,merge"],
        ["config", "--set", "gates.task_pipeline", "implement,merge"],
    ):
        code, out, err = run_cli(tree, *step)
        assert code != OK and "human-approval gate" in out + err, out + err
        assert _file(tree).read_text("utf-8") == seed
    if declared == "worktree":
        code, out, err = run_cli(tree, "workflow", "pipeline", "task", "implement,ci,signoff,merge")
        assert code == OK, out + err


def test_a_dry_run_writes_neither(proj, tree):
    for verb in ("pipeline", "gate", "drop"):
        assert run_cli(tree, *WRITES[verb], "--dry-run")[0] == OK
    assert _file(proj).read_text("utf-8") == _file(tree).read_text("utf-8") == SEED


#: The shipped pipeline in another order: an agent may write it, for it drops no gate.
SAME_GATES = sorted(Config().gates.task_pipeline)


def _call(proj: Path, tree: Path, tool: str, args: dict) -> dict:
    return mcp.Server(proj, called_from=tree).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }
    )["result"]


@pytest.mark.parametrize(
    ("tool", "args", "written"),
    [
        (
            "ddflow_workflow_pipeline",
            {"which": "task", "gates": ",".join(SAME_GATES)},
            lambda d: d["gates"]["task_pipeline"] == SAME_GATES,
        ),
        (
            "ddflow_workflow_gate",
            {"id": "bug_hunt", "into": "task", "required": True},
            lambda d: "bug_hunt" in d["gates"]["required"],
        ),
        (
            "ddflow_reviewers_detect",
            {"write": True, "shared": True},
            lambda d: [r["model"] for r in d["reviewer"]] == ["m"],
        ),
    ],
)
def test_so_does_a_server_that_stands_in_a_worktree(proj, tree, monkeypatch, tool, args, written):
    monkeypatch.setattr(RV, "detect", lambda *a, **k: [("http://127.0.0.1:1/v1", "x", ["m"])])
    got = _call(proj, tree, tool, args)
    assert not got.get("isError") and "refusal" not in str(got), got
    assert _file(proj).read_text("utf-8") == SEED
    assert written(_data(tree)) and _data(tree)["review"] == {"max_rounds": 4}, _data(tree)


def test_an_agents_drop_is_judged_on_the_pipeline_of_its_own_checkout(proj, tree):
    """An agent may drop no gate, so the reply tells which pipeline was read: the worktree's has no
    `bug_hunt` left, the primary's has."""
    assert run_cli(tree, *WRITES["drop"])[0] == OK
    before = _file(tree).read_text("utf-8")
    here = _call(proj, tree, "ddflow_workflow_drop", {"id": "bug_hunt"})
    there = _call(proj, proj, "ddflow_workflow_drop", {"id": "bug_hunt"})
    assert "loosening" in str(there), there
    assert here["_meta"]["exit"] == 2 and "bug_hunt" in str(here["content"]), here
    assert "loosening" not in str(here), here
    assert _file(proj).read_text("utf-8") == SEED and _file(tree).read_text("utf-8") == before


def test_another_agent_on_the_same_connection_is_not_in_its_worktree(proj, tree):
    """Where the connection stands says nothing about a subagent that shares it (B11e4c5a185)."""
    got = _call(
        proj,
        tree,
        "ddflow_workflow_pipeline",
        {"which": "task", "gates": ",".join(SAME_GATES), "as_agent": "helper"},
    )
    assert not got.get("isError") and "refusal" not in str(got), got
    assert _file(tree).read_text("utf-8") == SEED and _pipeline(proj) == SAME_GATES


@pytest.mark.parametrize("shared", [True, False])
def test_the_family_shown_is_the_one_of_the_checkout_written(proj, tree, monkeypatch, shared):
    monkeypatch.setattr(RV, "detect", lambda *a, **k: [("http://127.0.0.1:1/v1", "x", ["house-1"])])
    for root, family in ((proj, "ours"), (tree, "theirs")):
        _file(root).write_text(f'{SEED}[agent.families]\nhouse = "{family}"\n', "utf-8")
    got = api.reviewers_detect(proj, write=True, shared=shared, where=tree)
    assert got.exit == OK, got.reason
    assert [r["family"] for r in got.data["found"]] == ["theirs" if shared else "ours"]


def test_a_reviewer_of_this_machine_stays_with_the_primary(proj, tree):
    code, out, err = run_cli(tree, "reviewers", "add", "--preset", "ollama", "--model", "m")
    assert code == OK, out + err
    assert (proj / ".ddflow" / "local" / "reviewers.toml").is_file()
    assert _file(proj).read_text("utf-8") == _file(tree).read_text("utf-8") == SEED
