"""The rest of `test_main_red_standalone`: split off to keep each test file under the size ratchet."""
# ruff: noqa: F811 -- the fixtures are imported, then named as parameters

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import pass_pipeline, run_cli
from fakeforge import STATE_ENV, Forge, install
from helpers import git as _git
from helpers import state as _state
from test_main_red_standalone import (
    CALC_OK,
    FILES,
    PYTEST,
    RED_ID,
    _branch,
    _change,
    _commit_files,
    _held,
    _hub_project,
    _merge,
    _project,
    _record,
    pr_red,  # noqa: F401 -- fixtures of the head file
)

from ddflow import api
from ddflow.config import Config
from ddflow.services import mainwatch as MW
from ddflow.services import red_proof as RP


def _hold_for(repo: Path, queued, **kw):
    return RP.forge_merge_hold(
        repo,
        Config.load(repo),
        _state(repo),
        "T1",
        base="main",
        head_sha=kw.get("head", "d" * 40),
        tip=lambda: _git(repo, "rev-parse", "main"),
        queued=queued,
    )


def test_a_queue_on_a_red_base_holds_before_any_run(repo: Path, monkeypatch) -> None:
    """The queue would land the proved head later, on a base no run has seen."""
    _project(repo)

    def unexpected(*a, **k):
        raise AssertionError("no run for a merge the queue would defer")

    monkeypatch.setattr(RP, "prove", unexpected)
    held, proof = _hold_for(repo, lambda: True)
    assert "merge queue" in held and proof is None
    held, proof = _hold_for(repo, lambda: None)
    assert "cannot be asked" in held and proof is None


def test_no_queue_on_a_red_base_proves_the_head(repo: Path) -> None:
    _project(repo)
    good = _branch(repo, "good", CALC_OK)
    held, proof = _hold_for(repo, lambda: False, head=good)
    assert not held and proof.ok


def test_the_reds_fix_needs_no_queue_answer(repo: Path, monkeypatch) -> None:
    state = MW.MainState(MW.RED, head="a" * 40, branch="main", new=(RED_ID,), fix_tasks=("T1",))
    monkeypatch.setattr(RP.MW, "current", lambda *a, **k: state)
    held, proof = RP.forge_merge_hold(
        Path(), Config(), object(), "T1", base="main", head_sha="d" * 40, tip=lambda: "c" * 40,
        queued=lambda: True,
    )  # fmt: skip
    assert not held and proof is None


def test_pr_sync_does_not_enqueue_on_a_red_queue_protected_base(pr_red) -> None:
    repo, forge = pr_red
    forge.set(merge_queue=True)
    _change(repo, "T1", CALC_OK)
    pass_pipeline(repo, "T1", omit=("merge",))
    code, out, err = run_cli(repo, "merge", "T1", "--model", "claude-opus-5")
    assert code == 0, out + err
    forge.edit(1, checks=[{"status": "COMPLETED", "conclusion": "SUCCESS"}], author="operator")
    forge.approve(1, login="alice")
    code, out, err = run_cli(repo, "--json", "pr", "sync")
    assert code == 0, out + err
    assert not forge.calls("pr", "merge"), "enqueued a head the queue would land later"
    assert "merge queue" in json.loads(out)["waiting"][0]["note"]


def test_a_deselected_test_of_the_change_makes_the_run_partial(repo: Path) -> None:
    """`--deselect` in the project's config would leave a changed test unrun but the run green."""
    two = (
        "from pkg.calc import double\n\n\ndef test_double():\n    assert double(2) == 4\n\n\n"
        "def test_double_b():\n    assert 0\n"
    )
    _project(
        repo, {"pytest.ini": "[pytest]\naddopts = --deselect=tests/test_calc.py::test_double_b\n"}
    )
    code, said = _merge(repo, "T1", {**CALC_OK, "tests/test_calc.py": two})
    _held(repo, code, said, "partial", "deselected")


def test_a_refusal_does_not_claim_a_whole_suite_that_never_ran(repo: Path) -> None:
    _hub_project(repo)
    code, said = _merge(repo, "T1", {"pkg/calc.py": "def double(x):\n    return 3 * x\n"})
    _held(repo, code, said, "tests/test_calc.py::test_double")
    assert "whole suite run" not in said


def test_a_command_narrowed_to_files_is_not_a_whole_suite(repo: Path) -> None:
    _hub_project(repo, command=f"{PYTEST} tests/test_calc.py")
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "whole suite", "narrowed")


def test_a_deselected_test_in_the_whole_suite_is_partial(repo: Path) -> None:
    """The deselected new failure must not be hidden behind a tolerated known red."""
    _hub_project(
        repo,
        {
            "pytest.ini": "[pytest]\naddopts = --deselect=tests/test_far.py::test_far\n",
            "tests/test_far.py": "def test_far():\n    assert 0\n",
        },
    )
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "partial", "deselected")


def test_the_environment_cannot_narrow_the_proof(repo: Path, monkeypatch) -> None:
    """An ambient PYTEST_ADDOPTS belongs to whoever runs ddflow, not to the project's suite."""
    monkeypatch.setenv("PYTEST_ADDOPTS", "--ignore=tests/test_far.py")
    _hub_project(repo, {"tests/test_far.py": "def test_far():\n    assert 0\n"})
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "tests/test_far.py::test_far")


def test_documents_only_needs_no_test_command(repo: Path) -> None:
    _project(repo)
    target = _git(repo, "rev-parse", "main")
    source = _branch(repo, "docs", {"notes.md": "words\n"})
    cfg = Config.load(repo)
    gates = RP.load_gates(repo, cfg)
    gates["unit_tests"] = replace(gates["unit_tests"], command="")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RP, "load_gates", lambda *a, **k: gates)
        docs = RP.prove(repo, cfg, source_sha=source, target_sha=target)
        code = RP.prove(repo, cfg, source_sha=_branch(repo, "code", CALC_OK), target_sha=target)
    assert docs.ok and docs.result == "documents-only"
    assert not code.ok and code.result == "unavailable"


def test_a_command_without_pytest_is_never_replaced_by_a_guess(repo: Path) -> None:
    """pytest.ini is present: ddflow must still not run its own pytest in place of `make test`."""
    _project(repo)
    target = _git(repo, "rev-parse", "main")
    source = _branch(repo, "code", CALC_OK)
    cfg = Config.load(repo)
    gates = RP.load_gates(repo, cfg)
    for command in ("make test", "npm test", "uv run python -m unittest"):
        gates["unit_tests"] = replace(gates["unit_tests"], command=command)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(RP, "load_gates", lambda *a, **k: gates)
            proof = RP.prove(repo, cfg, source_sha=source, target_sha=target)
        assert not proof.ok and proof.result == "unavailable", (command, proof.text())
        assert "test runner" in proof.why


def test_a_skipped_test_of_the_change_is_not_verified(repo: Path) -> None:
    """One own test passes, another is skipped: the skipped one has not run."""
    _project(repo)
    skipped = (
        "import pytest\n\n\ndef test_ran():\n    pass\n\n\n"
        "@pytest.mark.skip(reason='later')\ndef test_never():\n    assert 0\n"
    )
    code, said = _merge(
        repo,
        "T1",
        {
            **CALC_OK,
            "tests/test_calc.py": FILES["tests/test_calc.py"],
            "tests/test_skip.py": skipped,
        },
    )
    _held(repo, code, said, "partial", "skipped", "tests/test_skip.py")


def test_a_skipped_covering_test_is_not_verified(repo: Path) -> None:
    """A covering test file has one passing test and one skipped test: the skipped one has not run."""
    covering = (
        "import pytest\nfrom pkg.calc import double\n\n\n"
        "def test_double():\n    assert double(2) == 4\n\n\n"
        "@pytest.mark.skip(reason='later')\ndef test_edge():\n    assert 0\n"
    )
    _project(repo, {"tests/test_calc.py": covering})
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "partial", "skipped", "tests/test_calc.py")


def test_a_suite_that_never_started_is_not_said_to_have_run(repo: Path) -> None:
    _project(repo)
    target = _git(repo, "rev-parse", "main")
    source = _branch(repo, "infra", {"pyproject.toml": "[project]\nname = 'x'\n"})
    cfg = Config.load(repo)
    gates = RP.load_gates(repo, cfg)
    gates["unit_tests"] = replace(gates["unit_tests"], command="make test")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RP, "load_gates", lambda *a, **k: gates)
        proof = RP.prove(repo, cfg, source_sha=source, target_sha=target)
    assert proof.result == "unavailable" and "whole suite run" not in proof.text()


def test_a_masked_exit_status_cannot_hide_failures(repo: Path) -> None:
    """`|| true` makes pytest's failures exit 0 and makes the command two commands: it holds
    (no run of it can be shown complete), whatever the summary says."""
    _project(
        repo, {"tests/test_far.py": "def test_far():\n    assert 0\n"}, command=f"{PYTEST} || true"
    )
    code, said = _merge(repo, "T1", {"pyproject.toml": "[project]\nname = 'x'\n"})
    _held(repo, code, said, "unavailable", "several commands")


def test_a_command_that_ignores_paths_is_not_a_whole_suite(repo: Path) -> None:
    _hub_project(
        repo,
        {"tests/test_far.py": "def test_far():\n    assert 0\n"},
        command=f"{PYTEST} --ignore=tests/test_far.py",
    )
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "narrowed")


def test_ignored_paths_from_the_gates_environment_are_not_a_whole_suite(repo: Path) -> None:
    _hub_project(repo, {"tests/test_far.py": "def test_far():\n    assert 0\n"})
    target = _git(repo, "rev-parse", "main")
    source = _branch(repo, "infra", {"pyproject.toml": "[project]\nname = 'x'\n"})
    cfg = Config.load(repo)
    gates = RP.load_gates(repo, cfg)
    env = {"PYTEST_ADDOPTS": "--ignore=tests/test_far.py"}
    gates["unit_tests"] = replace(gates["unit_tests"], env=env)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(RP, "load_gates", lambda *a, **k: gates)
        proof = RP.prove(repo, cfg, source_sha=source, target_sha=target)
    assert not proof.ok and "narrowed" in proof.why, proof.text()


def test_an_ignored_test_file_of_the_change_is_not_verified(repo: Path) -> None:
    """The named run needs the same narrowing check as the suite."""
    _project(repo, {"pytest.ini": "[pytest]\naddopts = --ignore=tests/test_skip.py\n"})
    code, said = _merge(
        repo,
        "T1",
        {**CALC_OK, "tests/test_skip.py": "def test_never():\n    assert 0\n"},
    )
    _held(repo, code, said, "narrowed", "tests/test_skip.py")


def test_one_test_says_whether_a_command_runs_pytest() -> None:
    assert RP.TS.runs_pytest("uv run pytest tests/ -q")
    assert RP.TS.runs_pytest("python -m pytest")
    assert RP.TS.runs_pytest("/venv/bin/py.test -x")
    assert not RP.TS.runs_pytest("make test")
    assert not RP.TS.runs_pytest("echo 'unterminated")
    assert RP.TS.pytest_at(["uv", "run", "pytest", "-q"]) == 2


def test_hold_stops_pr_sync_after_base_turns_red(repo: Path, tmp_path: Path, monkeypatch) -> None:
    """B-redhold-pr-sync: a request opened while green must not be merged by pr sync after the
    base turns red under [merge].when_main_red = hold."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    _git(repo, "remote", "add", "origin", str(remote))
    run_cli(repo, "init")
    run_cli(repo, "config", "gate.unit_tests.command", PYTEST)
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write(
            '\n[flow]\nintegration = "pr"\nforge = "github"\n[merge]\nwhen_main_red = "hold"\n'
        )
    first = _commit_files(repo, FILES, "sources")
    _record(repo, first, {})
    _git(repo, "push", "-q", "origin", "main")
    bindir, state = install(tmp_path, remote)
    monkeypatch.setenv("PATH", f"{bindir}:{Path('/usr/bin')}:{Path('/bin')}")
    monkeypatch.setenv(STATE_ENV, str(state))
    forge = Forge(state)
    forge.set(viewer="operator")

    # Open the PR while main is green.
    _change(repo, "T1", CALC_OK)
    pass_pipeline(repo, "T1", omit=("merge",))
    code, out, err = run_cli(repo, "merge", "T1", "--model", "claude-opus-5")
    assert code == 0, out + err

    # Now main turns red and is pushed to origin.
    second = _commit_files(repo, {"base.md": "red\n"}, "base turns red")
    _record(repo, second, {RED_ID: ""})
    _git(repo, "push", "-q", "origin", "main")

    # Approve the PR and run pr sync: hold must stop the forge merge.
    forge.edit(1, checks=[{"status": "COMPLETED", "conclusion": "SUCCESS"}], author="operator")
    forge.approve(1, login="alice")
    code, out, err = run_cli(repo, "--json", "pr", "sync")
    assert code == 0, out + err
    body = json.loads(out)
    assert not forge.calls("pr", "merge"), "pr sync merged despite when_main_red = hold"
    assert "when_main_red = hold" in body["waiting"][0]["note"]

    # Also verify an approved PR on a green base DOES merge under hold.
    green_head = _commit_files(repo, {"base.md": "green\n"}, "base green again")
    _record(repo, green_head, {})
    _git(repo, "push", "-q", "origin", "main")
    code, out, err = run_cli(repo, "--json", "pr", "sync")
    assert code == 0, out + err
    assert forge.calls("pr", "merge"), "pr sync did not merge on green base under hold"


def test_hold_stops_auto_merge_on_red_base(pr_red) -> None:
    """B-redhold-pr-sync: pr_merge = auto must not arm auto-merge when base is red under hold."""
    from ddflow.infra.log import EventLog
    from ddflow.services.flow import open_request

    repo, forge = pr_red
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write('pr_merge = "auto"\n[merge]\nwhen_main_red = "hold"\n')
    _change(repo, "T1", CALC_OK)
    pass_pipeline(repo, "T1", omit=("merge",))
    opened = open_request(repo, Config.load(repo), EventLog(repo), "T1", model="claude-opus-5")
    assert opened.ok
    assert not forge.calls("pr", "merge"), (
        "open_request armed auto-merge despite when_main_red = hold"
    )
    assert any(
        "auto-merge not requested" in w and "when_main_red = hold" in w for w in opened.warnings
    )


def test_hold_gates_forge_merge_hold_unless_green_or_fix(repo: Path, monkeypatch) -> None:
    """Under hold, forge_merge_hold holds on red or unreadable tip, and allows green or fix."""
    _project(repo)
    cfg = Config.load(repo)
    cfg.merge.when_main_red = "hold"
    head = _git(repo, "rev-parse", "HEAD")

    held, proof = RP.forge_merge_hold(
        repo,
        cfg,
        _state(repo),
        "T1",
        base="main",
        head_sha="d" * 40,
        tip=lambda: "",
        queued=lambda: False,
    )
    assert "cannot be read" in held and proof is None

    held, proof = RP.forge_merge_hold(
        repo,
        cfg,
        _state(repo),
        "T1",
        base="main",
        head_sha="d" * 40,
        tip=lambda: head,
        queued=lambda: False,
    )
    assert "when_main_red = hold" in held and proof is None

    green_state = MW.MainState(MW.GREEN, head=head, branch="main")
    monkeypatch.setattr(RP.MW, "current", lambda *a, **k: green_state)
    held, proof = RP.forge_merge_hold(
        repo,
        cfg,
        _state(repo),
        "T1",
        base="main",
        head_sha="d" * 40,
        tip=lambda: head,
        queued=lambda: False,
    )
    assert not held and proof is None

    fix_state = MW.MainState(MW.RED, head=head, branch="main", new=(RED_ID,), fix_tasks=("T9",))
    monkeypatch.setattr(RP.MW, "current", lambda *a, **k: fix_state)
    held, proof = RP.forge_merge_hold(
        repo,
        cfg,
        _state(repo),
        "T9",
        base="main",
        head_sha="d" * 40,
        tip=lambda: head,
        queued=lambda: False,
    )
    assert not held and proof is None


# ---- the whole suite left to the scheduled run (D-deferred-full-suite-2026-12-01, item 3) -----


def test_an_unnarrowable_change_lands_awaiting_the_scheduled_run_not_a_suite_run(
    repo: Path,
) -> None:
    from ddflow.services import deferred as D

    _hub_project(repo, {"tests/test_far.py": "def test_far():\n    assert 0\n"})
    run_cli(repo, "config", "ci.full_suite_interval_s", "14400")
    _change(repo, "T1", CALC_OK)
    holder = _state(repo).items["T1"].lease.holder
    from ddflow.api.gates import Evidence, record
    from ddflow.services.gates.handrecord import CI_RUN

    record(  # a ci that ran: the deferral the proof adds is then made durable on it
        repo,
        "T1",
        "ci",
        outcome="passed",
        evidence=Evidence(note="n", ran_by=CI_RUN, ci_scope={"scope": "selected"}),
        agent=holder,
    )
    result = api.merge_item(repo, "T1", agent=holder)
    assert result.exit == 0, getattr(result, "reason", "")
    proof = result.data["red_proof"]
    # the named tests passed; test_far (a new failure the suite would hold on) never ran
    assert proof["result"] == "deferred" and proof["tests"] == ["tests/test_calc.py"]
    assert "whole_suite" not in proof or not proof["whole_suite"]
    assert "scheduled run" in proof["why"]
    assert [r.item for r in D.Store(repo / ".ddflow" / "local" / "deferred.json").requests()] == [
        "T1"
    ]  # and the merge left the request the scheduled run settles
    # durable: the item's ci gate is a deferred partial, so a lost store is rebuilt from it
    from ddflow.services.gates import deferred_outcome as DO

    assert DO.awaits_deferred_run(_state(repo).items["T1"])
    (repo / ".ddflow" / "local" / "deferred.json").unlink()
    from ddflow.services.ci import deferred_run as DR

    store = DR.store_for(repo)
    assert DR.rebuild_from_gates(store, _state(repo).items, now=1.0) == 1
    assert [r.item for r in store.requests()] == ["T1"]


def test_a_command_narrowed_to_files_never_defers_the_whole_suite(repo: Path) -> None:
    narrowed = f"{PYTEST} tests/test_calc.py"
    _hub_project(repo, {"tests/test_far.py": "def test_far():\n    assert 0\n"}, command=narrowed)
    run_cli(repo, "config", "ci.full_suite_interval_s", "14400")
    code, said = _merge(repo, "T1", CALC_OK)
    _held(repo, code, said, "narrowed")  # unavailable, never a deferral that nothing could settle


def test_a_forge_merge_is_held_when_the_proof_defers_the_whole_suite(repo: Path) -> None:
    _hub_project(repo)
    run_cli(repo, "config", "ci.full_suite_interval_s", "14400")
    cfg = Config.load(repo)
    base = _git(repo, "rev-parse", "main")
    head = _branch(repo, "hubby", CALC_OK)
    held, proof = RP.forge_merge_hold(
        repo,
        cfg,
        _state(repo),
        "T1",
        base="main",
        head_sha=head,
        tip=lambda: base,
        queued=lambda: False,
    )
    assert proof.result == "deferred" and "scheduled run" in held  # no bookkeeping on the forge
