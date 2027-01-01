"""An item that waits for the operator is not completed by its sub-tasks
(B-settled-children-advice-completes-operator-gated-item): its own run never happened.

Ports and adapters: none new. Each test works in pytest's disposable repository.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import run_cli


def _project(repo: Path, tags: str) -> None:
    """RUN, tagged ``tags``, whose one sub-task PREP is done."""
    steps = [
        ["init"],
        ["task", "add", "RUN", "--title", "the stress run", "--tags", tags],
        ["task", "add", "PREP", "--title", "preparation", "--parent", "RUN"],
        ["complete", "PREP", "--force"],
    ]
    for step in steps:
        code, out, err = run_cli(repo, *step)
        assert code == 0, f"{step}: {out}{err}"


def _state(repo: Path, item: str) -> str:
    code, out, err = run_cli(repo, "--json", "show", item)
    assert code == 0, out + err
    return json.loads(out)["state"]


def _said(repo: Path, *argv: str) -> tuple[int, str]:
    code, out, err = run_cli(repo, *argv)
    return code, out + err


@pytest.mark.parametrize("tags", ["operator-gated", "acceptance,operator-gated"])
def test_the_advice_names_the_go_ahead_and_not_complete(repo, tags):
    _project(repo, tags)
    _code, shown = _said(repo, "show", "RUN")
    assert "ddflow complete RUN" not in shown, shown
    assert "operator" in shown and "claim RUN --approval request" in shown, shown


def test_complete_refuses_without_a_run_of_its_own(repo):
    _project(repo, "operator-gated")
    assert _state(repo, "RUN") != "done", "finishing the sub-task completed the gated parent"
    code, said = _said(repo, "complete", "RUN", "--model", "some-model")
    assert code == 3, said
    assert _state(repo, "RUN") != "done"


def test_it_is_not_claimed_without_the_go_ahead(repo):
    _project(repo, "operator-gated")
    code, said = _said(repo, "claim", "RUN", "--no-worktree")
    assert code == 3 and "--approval request" in said, said


def test_an_untagged_item_is_still_completed_by_its_sub_tasks(repo):
    _project(repo, "acceptance")  # finishing the last sub-task takes the parent with it
    assert _state(repo, "RUN") == "done"


def test_the_advised_route_files_the_request_with_the_operator(repo):
    _project(repo, "operator-gated")
    code, said = _said(repo, "claim", "RUN", "--no-worktree", "--approval", "request")
    assert code == 3 and "requested" in said and "approvals approve" in said, said
