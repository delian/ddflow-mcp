"""`ddflow workflow pipeline|gate|drop` and `reviewers ... --shared` write the committed config of the
checkout they run in (B656aa0cd5e), as `ddflow config` does (B542ea15064): from a linked worktree they
changed the primary's file and left the branch with nothing."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git_quiet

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
    assert run_cli(repo, "init")[0] == OK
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
    code, out, err = run_cli(tree, "workflow", "pipeline", "phase", "smoke,merge")
    assert code == OK, out + err
    assert _data(tree)["gates"]["phase_pipeline"] == ["smoke", "merge"]


def test_a_dry_run_writes_neither(proj, tree):
    for verb in ("pipeline", "gate", "drop"):
        assert run_cli(tree, *WRITES[verb], "--dry-run")[0] == OK
    assert _file(proj).read_text("utf-8") == _file(tree).read_text("utf-8") == SEED


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("ddflow_workflow_pipeline", {"which": "task", "gates": "implement,ci,unit_tests,merge"}),
        ("ddflow_workflow_gate", {"id": "smoke", "command": "true", "into": "task"}),
        ("ddflow_workflow_drop", {"id": "bug_hunt"}),
        ("ddflow_reviewers_detect", {"write": True, "shared": True}),
    ],
)
def test_so_does_a_server_that_stands_in_a_worktree(proj, tree, monkeypatch, tool, args):
    monkeypatch.setattr(RV, "detect", lambda *a, **k: [("http://127.0.0.1:1/v1", "x", ["m"])])
    server = mcp.Server(proj, called_from=tree)
    got = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }
    )["result"]
    assert not got.get("isError"), got
    assert _file(proj).read_text("utf-8") == SEED and _file(tree).read_text("utf-8") != SEED


def test_a_reviewer_of_this_machine_stays_with_the_primary(proj, tree):
    code, out, err = run_cli(tree, "reviewers", "add", "--preset", "ollama", "--model", "m")
    assert code == OK, out + err
    assert (proj / ".ddflow" / "local" / "reviewers.toml").is_file()
    assert _file(proj).read_text("utf-8") == _file(tree).read_text("utf-8") == SEED
