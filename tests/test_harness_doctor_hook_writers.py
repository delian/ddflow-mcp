"""`ddflow harness doctor` asks the hook WRITERS, not the claude/gemini table, whether ddflow
can write an agent's hooks (B-cursor-doctor-no-writer: Cursor was called writer-less though
`ddflow hooks install --harness cursor` writes .cursor/hooks.json)."""

from __future__ import annotations

import json

from conftest import run_cli

from ddflow.api import harness_view


def _hook_findings(repo, harness):
    out = harness_view(repo, what="doctor", id=harness)
    return [f for f in out.data["findings"] if f["area"] == "hooks"]


def test_cursor_missing_hooks_are_a_fixable_finding_not_a_missing_writer(repo):
    found = _hook_findings(repo, "cursor")
    assert found, "an agent with no hooks file has missing hooks"
    assert not any("no writer" in f["what"] for f in found)
    assert all(f["remedy"] == "ddflow hooks install --harness cursor" for f in found)


def test_cursor_hooks_installed_by_ddflow_leave_no_hook_finding(repo):
    assert run_cli(repo, "hooks", "install", "--harness", "cursor")[0] == 0
    assert (repo / ".cursor/hooks.json").is_file()
    assert _hook_findings(repo, "cursor") == []


def test_a_cursor_hooks_file_that_cannot_be_read_is_a_finding(repo):
    (repo / ".cursor").mkdir()
    (repo / ".cursor/hooks.json").write_text("{not json")
    found = _hook_findings(repo, "cursor")
    assert found and "cannot be read" in found[0]["what"]
    json.dumps(found)


def test_a_shared_hook_file_owned_by_another_harness_is_named_not_called_missing(repo):
    assert run_cli(repo, "hooks", "install", "--harness", "copilot")[0] == 0
    found = _hook_findings(repo, "vscode")
    assert len(found) == 1 and "copilot" in found[0]["what"]
    assert "uninstall --harness copilot" in found[0]["remedy"]
