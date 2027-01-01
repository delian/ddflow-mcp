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
from _templates import installed_project
from conftest import run_cli
from helpers import git as _git
from test_ci_selected_scope import _write, project, stubs  # noqa: F401 - fixtures

from ddflow.api import cirun as A
from ddflow.api import review as RA
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import gates as G
from ddflow.services.gates import branch_held as BH
from ddflow.services.gates import evidence as GE
from ddflow.services.gates import measured as GM

#: What stands in for someone editing while the gate's command runs.
EDIT = "echo 'x = 2' > x.py"


def _setup(repo: Path, gate: str, script: str) -> None:
    installed_project(repo)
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
@pytest.mark.parametrize("then", ["commit", "put back"])
def test_an_edit_made_while_the_command_ran_is_not_counted_as_tested(repo, gate, then):
    _setup(repo, gate, EDIT)
    _outcome, ev = _run(repo, gate)
    if then == "commit":
        _commit_all(repo)
    else:
        (repo / "x.py").write_text("x = 1\n")

    code, text = _merge(repo)

    assert ev["changed_during_run"] == ["x.py"] and ev["tree_sha"] == ev["started_tree_sha"], ev
    assert code == 3 and "files changed while it ran (x.py)" in text, text


def test_a_command_that_rewrites_a_file_passes_once_it_holds_still(repo):
    _setup(repo, "unit_tests", EDIT)
    _run(repo, "unit_tests")
    _commit_all(repo)

    outcome, ev = _run(repo, "unit_tests")
    code, text = _merge(repo)

    assert outcome == "passed" and "changed_during_run" not in ev, (outcome, ev)
    assert code == 0, text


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
def test_an_untracked_file_of_the_item_written_during_the_run_is_named(repo, before, script):
    _setup(repo, "unit_tests", script)
    if before is not None:
        (repo / "new.py").write_text(before)

    outcome, ev = _run(repo, "unit_tests")

    code, text = _merge(repo)

    assert outcome == "passed" and ev["changed_during_run"] == ["new.py"], (outcome, ev)
    assert code == 3 and "files changed while it ran" in text, text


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


def test_a_tracked_file_deleted_before_the_run_and_put_back_during_it_refuses_the_merge(repo):
    _setup(repo, "unit_tests", "git show HEAD:README.md > README.md")
    (repo / "README.md").unlink()

    outcome, ev = _run(repo, "unit_tests")

    code, text = _merge(repo)

    assert outcome == "passed" and ev["changed_during_run"] == ["README.md"], (outcome, ev)
    assert code == 3 and "files changed while it ran" in text, text


def test_a_run_judged_by_other_globs_is_not_the_same_run(repo):
    """A cached or shared verdict was held to one item's files."""
    _setup(repo, "unit_tests", "true")
    gate = G.load_gates(repo, Config.load(repo))["unit_tests"]

    keys = [G.run_command_gate(gate, repo, work=work)[1]["cache_key"] for work in ([], ["*.py"])]

    assert keys[0] != keys[1], keys


def test_an_index_with_no_files_tracks_none(tmp_path):
    """An empty listing is an answer, not a listing that failed."""
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-qm", "empty", "--allow-empty")
    (tmp_path / "scratch").write_text("a\n")
    started = BH.tree_at_start(tmp_path, _git(tmp_path, "rev-parse", "HEAD").strip())
    (tmp_path / "scratch").write_text("b\n")

    assert started.tracked == frozenset() and BH._moved(tmp_path, started, []) == []


def test_a_round_kept_over_an_unreachable_delta_keeps_the_tree_it_read(repo):
    """The copy of an earlier round was not read again, so it names no newer tree."""
    _setup(repo, "unit_tests", "true")
    cfg, log = Config.load(repo), EventLog(repo, "lane")
    gates = G.load_gates(repo, cfg)
    read = GE.tree_identity(repo)

    def critic(outcome: str, **evidence) -> dict:
        it = fold(log.read_all(), strict=False).items["T1"]
        reason = "" if outcome == "passed" else "unreachable"
        GM.record_measured(
            log, cfg, repo, it, "critic", outcome, gates=gates, tree=repo,
            reason=reason, evidence=evidence, by="gemini-2.5-pro",
        )  # fmt: skip
        return fold(log.read_all(), strict=False).items["T1"].gates["critic"].evidence

    critic("passed", review_kind="full", reviewed_tree=read)
    (repo / "x.py").write_text("x = 2\n")
    after = critic("unavailable", review_kind="delta")

    assert after["round_kept"] and after["tree_sha"] == read, after
