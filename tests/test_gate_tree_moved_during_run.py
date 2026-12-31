"""A command gate's pass counts only for the tree that was tested
(B-ci-pass-stored-under-edits-made-during-run).

The evidence took the tree's identity when the run ENDED, so files edited while it ran and
committed afterwards counted as tested, and `merge` accepted them.
"""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git
from test_ci_selected_scope import _write, project, stubs  # noqa: F401 - fixtures

from ddflow.api import cirun as A
from ddflow.api import review as RA
from ddflow.infra.log import EventLog
from ddflow.services.gates import evidence as GE

#: What stands in for someone editing while the gate's command runs.
EDIT = "echo 'x = 2' > x.py"


def _setup(repo: Path, gate: str, script: str) -> None:
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        '[worktree]\nenabled = false\n[gates]\nrequired = ["implement", "merge"]\n'
        f'[gate.{gate}]\ncommand = "sh .gate.sh"\n'
    )
    (repo / ".gate.sh").write_text(script + "\n")
    (repo / ".gitignore").write_text("*.log\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "*.py")
    _git(repo, "checkout", "-q", "-b", "feat")
    (repo / "x.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work")


def _run(repo: Path, gate: str) -> tuple[str, dict]:
    code, out, err = run_cli(repo, "gate", "run", "T1", gate)
    for event in reversed(list(EventLog(repo, "reader").read_all())):
        if event.kind.startswith("gate.") and event.data.get("gate") == gate:
            if "evidence" in event.data:
                return event.kind.removeprefix("gate."), event.data["evidence"]
    raise AssertionError(f"no {gate} outcome: {code} {out} {err}")


def _commit_all(repo: Path) -> None:
    _git(repo, "add", "-A", "--", ".", ":!.ddflow")
    _git(repo, "commit", "-qm", "later")


def _merge(repo: Path) -> tuple[int, str]:
    code, out, err = run_cli(repo, "merge", "T1", "--branch", "feat", "--allow-dirty")
    return code, out + err


@pytest.mark.parametrize("gate", ["unit_tests", "ci"])
def test_an_edit_made_while_the_command_ran_is_not_counted_as_tested(repo, gate):
    _setup(repo, gate, EDIT)
    outcome, ev = _run(repo, gate)

    assert outcome == "unavailable", (outcome, ev)
    assert ev["changed_during_run"] == ["x.py"] and ev["tree_sha"] == ev["started_tree_sha"]


def test_a_file_added_outside_the_items_globs_makes_the_pass_stale(repo):
    _setup(repo, "unit_tests", "echo 'y = 1' > new.txt")
    outcome, ev = _run(repo, "unit_tests")
    assert outcome == "passed" and ev["tree_sha"] == ev["started_tree_sha"], (outcome, ev)
    _commit_all(repo)

    code, text = _merge(repo)

    assert code == 3 and "evidence is stale" in text.lower(), text


@pytest.mark.parametrize(
    "before, script",
    [
        (None, "echo 'y = 1' > new.py"),  # the item's globs are *.py
        ("y = 0\n", "echo 'y = 1' > new.py"),  # there before the run, and edited under it
    ],
)
def test_an_untracked_file_of_the_item_written_during_the_run_is_not_a_pass(repo, before, script):
    _setup(repo, "unit_tests", script)
    if before is not None:
        (repo / "new.py").write_text(before)

    outcome, ev = _run(repo, "unit_tests")

    assert outcome == "unavailable" and ev["changed_during_run"] == ["new.py"], (outcome, ev)


@pytest.mark.parametrize(
    "script",
    [
        "echo done > report.log",  # ignored
        "echo done > report.txt",  # untracked, never committed
        "date +%N > report.txt",
        "mkdir -p .ddflow/events && echo '{}' >> .ddflow/events/other.log",
    ],
)
def test_what_a_run_writes_leaves_the_pass_standing(repo, script):
    _setup(repo, "unit_tests", script)
    (repo / "report.txt").write_text("an earlier run's\n")

    outcome, ev = _run(repo, "unit_tests")
    code, text = _merge(repo)

    assert outcome == "passed", (outcome, ev)
    assert code == 0, text


def test_a_ci_verdict_is_about_the_commit_it_exported_not_the_uncommitted_edits(repo):
    said = 'ddflow-ci-run {\\"tested_sha\\":\\"%s\\"}'
    _setup(repo, "ci", f'printf "{said}\\n" "$(git rev-parse HEAD)"')
    (repo / "x.py").write_text("x = 2\n")  # there before the run; ci tests the commit

    outcome, ev = _run(repo, "ci")
    _commit_all(repo)
    code, text = _merge(repo)

    assert outcome == "passed" and ev["tree_sha"] == f"{ev['ran_in']['head'][:12]}+clean", ev
    assert code == 3 and "evidence is stale" in text.lower(), text


def test_the_identity_of_an_unchanged_tree_is_what_it_was(repo):
    _setup(repo, "unit_tests", "true")
    before = GE.tree_identity(repo)

    outcome, ev = _run(repo, "unit_tests")

    assert outcome == "passed" and ev["tree_sha"] == before and "tree_sha_end" not in ev, ev


def test_a_direct_ci_run_names_the_commit_it_exported(project, stubs):  # noqa: F811
    """`ddflow ci run` records the gate itself, a second path to the same evidence."""
    (project / ".ddflow" / "config.toml").write_text('[gates]\ntask_pipeline = ["ci", "merge"]\n')
    _write(project, {})
    run_cli(project, "task", "add", "T1", "--title", "one", "--globs", "pkg/**")
    code, out, err = run_cli(project, "claim", "T1")
    assert code == 0, out + err
    _code, out, _err = run_cli(project, "--json", "show", "T1")
    tree = project / json.loads(out)["worktree"]
    _write(tree, {"pkg/mod.py": "A = 2\n"})
    (tree / "pkg" / "mod.py").write_text("A = 3\n")  # not committed: ci cannot see it

    A.run(project, ref="T1")
    _commit_all(tree)
    code, out, err = run_cli(project, "merge", "T1")

    _code, shown, _err = run_cli(project, "--json", "show", "T1")
    ev = json.loads(shown)["gates"]["ci"]["evidence"]
    assert ev["tree_sha"] == f"{ev['ci_scope']['sha'][:12]}+clean", ev
    assert code == 3 and "evidence is stale" in (out + err).lower(), out + err


def test_an_edit_made_while_a_review_ran_is_not_counted_as_reviewed(repo, tmp_path):
    """Reviews read a frozen snapshot and record its files, so they need no other rule."""
    cli = tmp_path / "editing-reviewer"
    cli.write_text(
        f"#!/bin/sh\ncat >/dev/null\necho 'x = 2' > '{repo}/x.py'\necho 'STATUS: NO FINDINGS'\n"
    )
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    _setup(repo, "unit_tests", "true")
    with (repo / ".ddflow" / "config.toml").open("a") as out:
        out.write(
            f'[[reviewer]]\nname = "fake"\nkind = "command"\ncommand = "{cli}"\n'
            'model = "gemini-2.5-pro"\ngates = ["critic"]\n'
        )
    answered = RA.review(repo, gate="critic", item="T1", branch="feat")
    assert (repo / "x.py").read_text() == "x = 2\n", answered.data
    _commit_all(repo)

    code, text = _merge(repo)

    assert code == 3 and "critic evidence is stale" in text, text
