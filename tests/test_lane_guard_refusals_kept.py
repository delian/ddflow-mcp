"""What a lane's guard refuses is kept, asked about and reported, as a refused ddflow command is
(B4a0c51aeeb). Trial 7: a refused roborev line and a refused edit were known to nobody.

Every lane plugin (opencode, Kilo) and lane hook (Claude, Codex) runs the same check with the
arguments of `lanehooks.check_argv`; here it gets the payload each of them sends. No client runs."""

from __future__ import annotations

import io
import json
from importlib import import_module
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli

from ddflow.api import refusal_ask as ASK
from ddflow.api.report import item_report
from ddflow.infra.log import EventLog
from ddflow.services import refusals as RF
from ddflow.services.swarm import lanehooks as LH
from ddflow.services.swarm import lanehooks_check as CK

LANE = "lane-a"
ROBOREV = "roborev --version && test -e .roborev.toml"
PATCH = "*** Begin Patch\n*** Update File: b.py\n@@\n-x\n+y\n*** End Patch"


@pytest.fixture
def repo(tmp_path) -> Path:
    where = installed_project(
        tmp_path / "p", ["task", "add", "T1", "--title", "one", "--globs", "a.py"]
    )
    assert run_cli(where, "claim", "T1", "--no-worktree", agent=LANE)[0] == 0
    return where


def _calls(repo: Path) -> dict[str, dict[str, dict]]:
    """harness -> what its lane sends for an edit outside the lease, and for the roborev line."""
    b = str(repo / "b.py")
    return {
        "opencode": {
            "edit": {"tool_name": "edit", "tool_input": {"path": b, "newString": "y"}},
            "shell": {"tool_name": "shell", "tool_input": {"command": ROBOREV}},
        },
        "kilo": {
            "edit": {"tool_name": "edit", "tool_input": {"filePath": b, "newString": "y"}},
            "shell": {"tool_name": "bash", "tool_input": {"command": ROBOREV}},
        },
        "claude": {
            "edit": {"tool_name": "Edit", "tool_input": {"file_path": b, "new_string": "y"}},
            "shell": {"tool_name": "Bash", "tool_input": {"command": ROBOREV}},
        },
        "codex": {
            "edit": {"tool_name": "apply_patch", "tool_input": {"command": PATCH}},
            "shell": {"tool_name": "Bash", "tool_input": {"command": ROBOREV}},
        },
    }


def _guard(repo: Path, monkeypatch, harness: str, call: dict) -> int:
    """The lane's check as `check_argv` starts it, with ``call`` on stdin."""
    argv = LH.check_argv(repo, LANE, repo, harness)
    payload = json.dumps(
        {**call, "cwd": str(repo), "session_id": "s", "hook_event_name": "PreToolUse"}
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    return CK.main(argv[argv.index("--repo") :])


def _kept(repo: Path) -> list:
    kept = RF.store(repo).read()
    return list(kept.rows) if kept else []


@pytest.mark.parametrize("harness", ["opencode", "kilo", "claude", "codex"])
def test_an_edit_and_a_line_that_a_lanes_guard_refuses_are_kept_and_asked_about(
    repo, monkeypatch, capsys, harness
):
    calls = _calls(repo)[harness]
    assert _guard(repo, monkeypatch, harness, calls["edit"]) == CK.REFUSE
    said_edit = capsys.readouterr().err
    assert _guard(repo, monkeypatch, harness, calls["shell"]) == CK.REFUSE
    said_shell = capsys.readouterr().err
    edit, shell = _kept(repo)
    assert (edit.agent, edit.outcome) == (LANE, RF.REFUSED) == (shell.agent, shell.outcome)
    assert edit.command == f"{calls['edit']['tool_name']} b.py" and "outside" in edit.reason
    assert shell.command == ROBOREV and "one plain roborev command" in shell.reason
    assert edit.reason[:80] in " ".join(said_edit.split()), "what the lane was told"
    assert shell.reason[:80] in " ".join(said_shell.split())
    asked = ASK.ask(repo, LANE)
    assert ROBOREV in asked and f"{calls['edit']['tool_name']} b.py" in asked
    report = item_report(repo, item="T1").data["text"]
    assert f"Refused `{ROBOREV}`" in report and "was not settled by the lane" in report


def test_a_command_of_the_forbidden_list_is_kept_once_in_the_log_as_before(repo, monkeypatch):
    call = {"tool_name": "bash", "tool_input": {"command": "git push origin main"}}
    assert _guard(repo, monkeypatch, "opencode", call) == CK.REFUSE
    notes = [e for e in EventLog(repo, LANE).read_all() if "forbidden-command" in str(e.data)]
    assert len(notes) == 1 and _kept(repo) == []
    assert ASK.ask(repo, LANE).count("git push origin main") >= 1


def test_an_allowed_call_keeps_nothing(repo, monkeypatch):
    for call in (
        {"tool_name": "edit", "tool_input": {"path": str(repo / "a.py")}},
        {"tool_name": "shell", "tool_input": {"command": "ls"}},
    ):
        assert _guard(repo, monkeypatch, "opencode", call) == 0
    assert _kept(repo) == []


def test_a_refusal_that_cannot_be_kept_is_refused_all_the_same(repo, monkeypatch, capsys):
    def boom(*_a, **_kw):
        raise RuntimeError("no store")

    monkeypatch.setattr(RF, "keep", boom)
    call = {"tool_name": "shell", "tool_input": {"command": ROBOREV}}
    assert _guard(repo, monkeypatch, "opencode", call) == CK.REFUSE
    assert "one plain roborev command" in capsys.readouterr().err


def test_a_project_without_ddflow_gets_no_file(tmp_path, monkeypatch):
    call = {"tool_name": "shell", "tool_input": {"command": ROBOREV}}
    assert _guard(tmp_path, monkeypatch, "opencode", call) == CK.REFUSE
    assert not (tmp_path / ".ddflow").exists()


def test_a_secret_in_a_refused_line_is_not_kept(repo, monkeypatch):
    token = "ghp_" + "a1B2" * 9
    call = {"tool_name": "shell", "tool_input": {"command": f"{ROBOREV} && echo {token}"}}
    assert _guard(repo, monkeypatch, "opencode", call) == CK.REFUSE
    assert token not in _kept(repo)[0].command


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_the_hook_of_a_session_keeps_a_refused_edit(repo, harness):
    """Claude and Codex outside a lane go through `ddflow hooks run pre_tool`."""
    hooks = import_module("ddflow.api.setup.hooks")
    call = {**_calls(repo)[harness]["edit"], "cwd": str(repo), "session_id": "s"}
    call["hook_event_name"] = "PreToolUse"
    out = hooks._run_hook(repo, "pre_tool", harness, LANE, json.dumps(call))
    assert "outside" in str(out.data), out.data
    (row,) = _kept(repo)
    assert row.agent == LANE and row.command.startswith(calls_tool(call))


def calls_tool(call: dict) -> str:
    return call["tool_name"]


# -- the two smaller gaps of the audit ----------------------------------------


def test_a_bug_that_was_drafted_and_never_filed_is_asked_about(repo):
    summary = "a fresh worktree has no pytest until uv run installs the test environment"
    line = ("bug", "found", "--check", "--summary", summary)
    run_cli(repo, *line, agent=LANE)
    asked = ASK.ask(repo, LANE)
    assert "drafted and not filed" in asked and summary in asked
    report = item_report(repo, item="T1").data["text"]
    assert f"Drafted and not filed: `{summary}`" in report
    assert run_cli(repo, "bug", "found", "--new", "--summary", summary, agent=LANE)[0] == 0
    assert ASK.ask(repo, LANE) == "", "filed: settled by its own words"


def test_a_draft_is_no_refused_command_in_the_counts(repo):
    run_cli(repo, "bug", "found", "--check", "--summary", "the list is cut too early", agent=LANE)
    kept = item_report(repo, item="T1", local=False).data["text"]
    assert (
        "1 draft(s) of a bug never filed" in kept and "command(s) that ddflow refused" not in kept
    )
    assert "the list is cut" not in kept, "the words stay on the machine"
    assert item_report(repo, item="T1").data["filed"]["refused"] == 0


def _job(repo: Path, jid: str, command: str, code: int, note: str = "") -> None:
    log = EventLog(repo, LANE)
    log.append("job.started", jid, {"item": "T1", "command": command})
    log.append("job.ended", jid, {"exit_code": code, "note": note})


def test_a_helper_that_ended_unavailable_is_under_not_done(repo):
    _job(repo, "J1", "uv run python -m ddflow.services.roborev_branch", 2, "no review enqueued")
    _job(repo, "J2", "pytest -q", 1, "red")
    _job(repo, "J3", "ddflow gate run T1 ci", 2)  # its gate says so itself
    not_done = item_report(repo, item="T1").data["text"].split("## Not done")[1]
    assert "job J1 (uv run python -m ddflow.services.roborev_branch) ended unavailable" in not_done
    assert "no review enqueued" in not_done
    assert "J2" not in not_done and "J3" not in not_done


def test_the_helpers_are_found_in_events_that_can_be_read_only_once(repo):
    from ddflow.services import report_closing as RC

    _job(repo, "J1", "roborev_branch", 2)
    events = EventLog(repo, LANE).read_all()

    def inside(_at, agent):
        return agent == LANE

    assert RC.helpers_out(iter(events), "T1", inside) == [
        "job J1 (roborev_branch) ended unavailable"
    ]


def test_a_draft_that_is_not_kept_here_is_not_said_to_be():
    from ddflow.services import refusals_open as RO
    from ddflow.services import report_closing as RC

    row = RO.Refused("RF1", "", "a draft", "", kept_here=False, draft=True)
    assert RC.number([row]) == ""
