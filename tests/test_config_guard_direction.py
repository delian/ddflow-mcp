"""The config guard judges a loosening by the value in force (bug Bb1a82816ec,
D-config-guard-answers-2026-11-30).

A change that tightens or keeps every listed check is free, also when the written file did not
hold the key yet or wrote a list as a comma string; a loosening stays refused."""

from __future__ import annotations

import pytest
from conftest import run_cli

from ddflow.config import Config
from ddflow.services import configwrite as CW

REFUSED = 3


def _file(repo):
    return repo / ".ddflow" / "config.toml"


def _set(repo, key, value, **kw):
    return CW.apply_edit(repo, CW.SetPairs([(key, value)]), **kw)


@pytest.mark.parametrize(
    "key,value",
    [
        # a comma string is a list to the loader; every gate stays, one is added (Q7dde2c396e:
        # taking ANY gate out decides what runs, so it needs a person)
        ("gates.task_pipeline", ",".join([*Config().gates.task_pipeline, "ci"])),
        # absent from the file: the shipped value is in force, and these only add
        ("gates.required", ["implement", "unit_tests", "merge", "standards"]),
        ("enforce.commit_without_lease", "block"),
        ("gates.doc_globs", ["docs/**"]),
    ],
)
def test_an_agent_may_tighten_or_keep_what_the_file_did_not_hold(repo, key, value):
    run_cli(repo, "init")
    out = _set(repo, key, value, agent="bot")
    assert not out.error, out.error


@pytest.mark.parametrize(
    "key,value",
    [
        ("gates.task_pipeline", "implement,merge"),
        ("gates.required", ["implement", "merge"]),
        ("gates.doc_globs", ["docs/**", "ddflow/**"]),
    ],
)
def test_an_agent_still_may_not_loosen(repo, key, value):
    run_cli(repo, "init")
    before = _file(repo).read_text()
    out = _set(repo, key, value, agent="bot")
    assert out.error and "needs the operator" in out.error
    assert _file(repo).read_text() == before


def test_a_local_edit_is_judged_over_the_committed_value(repo):
    run_cli(repo, "init")
    _file(repo).write_text(
        _file(repo).read_text()
        + '\n[gates]\nrequired = ["implement", "unit_tests", "merge", "critic"]\n'
    )
    out = _set(
        repo, "gates.required", ["implement", "unit_tests", "merge"], layer="local", agent="bot"
    )
    assert out.error and "needs the operator" in out.error


def test_an_agent_is_refused_over_the_cli(repo):
    run_cli(repo, "init")
    code, _out, err = run_cli(repo, "workflow", "drop", "unit_tests", agent="bot")
    assert code == REFUSED and "needs the operator" in err, err


def test_no_writer_turns_the_typed_chat_opt_in_on(repo):
    run_cli(repo, "init")
    out = _set(repo, "approvals.accept_chat_for_t3", CW.Spelled("true"), approved=True)
    assert out.error and "no tool writes it" in out.error


def test_a_local_override_does_not_hide_a_committed_loosening(repo):
    """A committed write is judged alone: every clone gets it without this machine's layer."""
    run_cli(repo, "init")
    kept = _set(
        repo, "gates.task_pipeline", "implement,unit_tests,merge", layer="local", approved=True
    )
    assert not kept.error, kept.error
    before = _file(repo).read_text()
    out = _set(repo, "gates.task_pipeline", "implement,merge", agent="bot")
    assert out.error and "needs the operator" in out.error
    assert _file(repo).read_text() == before


def test_a_kind_override_is_judged_against_the_pipeline_that_kind_ran(repo):
    """A kind with no override runs its base pipeline: keeping or tightening it is free."""
    run_cli(repo, "init")
    kept = '[gates.kind_pipelines]\ndoc = ["rules", "implement", "standards", "dedupe", "merge"]\n'
    out = CW.apply_edit(repo, CW.AppendText(kept), agent="bot")
    assert not out.error, out.error


def test_a_kind_override_that_drops_unit_tests_is_still_refused(repo):
    run_cli(repo, "init")
    out = CW.apply_edit(
        repo, CW.AppendText('[gates.kind_pipelines]\nbug = ["implement", "merge"]\n'), agent="bot"
    )
    assert out.error and "needs the operator" in out.error
