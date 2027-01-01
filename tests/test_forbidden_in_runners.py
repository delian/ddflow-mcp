"""ddflow's own runners refuse the commands an agent's shell may not run (B61cda7a74a).

The pre-tool hook judges what an agent types into its shell. A command handed to `ddflow job run`,
`ddflow ci run --command`, `bisect`, `perf run --cmd` or `lanes pty --cmd` was judged by nobody,
and over MCP no shell hook exists at all. Nothing here is executed: each refused command would
leave a file behind if it were, and none may.
"""

from __future__ import annotations

import json
import re

import pytest
from conftest import run_cli

from ddflow.api import refusal_notes as RN
from ddflow.api.report import item_report
from ddflow.config import Config
from ddflow.services import forbidden as FB
from ddflow.services import refusals as RF
from ddflow.surfaces.mcp import Server


def _refused(*args, **kw):
    """The check itself, asked for late: the doors' tests must run, and fail, without it."""
    from ddflow.services import forbidden_runners as FR

    return FR.refused(*args, **kw)


AGENT = "lane-a"
REFUSED = 3
#: A made-up command the project forbids, harmless if it did run; the file says whether it ran.
WORD = "frobnicate"
BAD = f"touch ran && {WORD} x"
DOORS = {
    "job": ("job", "run", "T1", "--", BAD),
    "ci": ("ci", "run", "--command", BAD),
    "bisect": ("bisect", "tests/test_x.py::test_a", "--cmd", BAD + " {tests}"),
    "perf": ("perf", "run", "--cmd", BAD),
    "pty": ("lanes", "pty", "lane-a", "--cmd", BAD),
}
TOOLS = {
    "job": ("ddflow_job_run", {"item": "T1", "command": BAD}),
    "ci": ("ddflow_ci", {"action": "run", "command": BAD}),
    "bisect": ("ddflow_bisect", {"victim": "tests/test_x.py::test_a", "cmd": BAD + " {tests}"}),
    "perf": ("ddflow_perf", {"action": "run", "cmd": BAD}),
}


@pytest.fixture
def proj(repo, monkeypatch):
    for name in ("DDFLOW_AGENT", "CLAUDECODE", FB.ENV_ALLOW):
        monkeypatch.delenv(name, raising=False)
    assert run_cli(repo, "init")[0] == 0
    path = repo / ".ddflow" / "config.toml"
    path.write_text(
        path.read_text()
        + f'\n[hooks]\nforbidden_commands = ["{WORD}", "onlythere @primary", "git stash"]\n'
    )
    assert run_cli(repo, "task", "add", "T1", "--title", "a", "--globs", "a/*")[0] == 0
    assert run_cli(repo, "claim", "T1", agent=AGENT)[0] == 0
    monkeypatch.chdir(repo)  # an in-process MCP call runs a command where this process stands
    return repo


def _ran(repo):
    return [p for p in repo.rglob("ran") if p.is_file()]


@pytest.mark.parametrize("door", DOORS)
def test_an_agents_forbidden_command_is_refused_at_every_door(proj, door):
    code, out, err = run_cli(proj, *DOORS[door], agent=AGENT)
    assert code == REFUSED and WORD in out + err and "ddflow refused" in out + err, out + err
    assert not _ran(proj)


@pytest.mark.parametrize("door", TOOLS)
def test_over_mcp_too_where_no_shell_hook_looks(proj, door):
    tool, args = TOOLS[door]
    call = {"name": tool, "arguments": {**args, "as_agent": AGENT}}
    reply = Server(proj).handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call})
    text = json.dumps(reply)
    assert "ddflow refused" in text and WORD in text, text[:600]
    assert not _ran(proj)


def test_the_switch_typed_before_the_command_lifts_nothing(proj, monkeypatch):
    """`DDFLOW_HOOKS_ALLOW=all ddflow job run ...` reaches this process as its environment."""
    monkeypatch.setenv(FB.ENV_ALLOW, "all")
    code, out, err = run_cli(proj, *DOORS["job"], agent=AGENT)
    assert code == REFUSED and WORD in out + err, out + err


def test_a_person_may_and_an_agents_ordinary_command_runs(proj):
    cfg = Config.load(proj)
    assert _refused(BAD, cfg, agent="", cwd=proj) == ""  # the operator's own shell
    assert _refused("make test && echo frobnicate", cfg, agent=AGENT, cwd=proj) == ""
    code, out, err = run_cli(proj, "job", "run", "T1", "--", "echo fine", agent=AGENT)
    assert code == 0, out + err


@pytest.mark.parametrize("door", DOORS)
def test_no_door_judges_the_operators_own_shell(proj, door):
    if door == "job":  # only the claim's holder may start one, and that is the lane
        assert run_cli(proj, "release", "T1", agent=AGENT)[0] == 0
        assert run_cli(proj, "claim", "T1")[0] == 0
    _code, out, err = run_cli(proj, *DOORS[door])
    assert "ddflow refused" not in out + err, out + err
    if door == "pty":
        run_cli(proj, "lanes", "pty", "lane-a", "--kind", "stop")


def test_the_whole_suite_is_for_the_runners_that_hold_a_slot(proj):
    cfg = Config.load(proj)
    assert "whole suite" in _refused("pytest -q", cfg, agent=AGENT, cwd=proj).lower()
    assert _refused("pytest -q", cfg, agent=AGENT, cwd=proj, runs_suites=True) == ""


def test_the_command_is_judged_where_it_would_run(proj):
    """An @primary entry holds in the primary checkout and not in the item's own tree."""
    cfg = Config.load(proj)
    tree = proj / ".ddflow" / "worktrees" / "T1"
    assert tree.is_dir()
    assert "onlythere" in _refused("onlythere x", cfg, agent=AGENT, cwd=proj)
    assert _refused("onlythere x", cfg, agent=AGENT, cwd=tree) == ""
    assert WORD in _refused(BAD, cfg, agent=AGENT, cwd=tree)  # any other entry holds there too


def test_a_check_that_cannot_run_refuses(proj, monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError("no registry")

    monkeypatch.setattr(FB, "check", broken)
    why = _refused("echo x", Config.load(proj), agent=AGENT, cwd=proj)
    assert "could not be checked" in why and "no registry" in why


def test_the_refusal_is_on_the_record(proj):
    assert run_cli(proj, *DOORS["job"], agent=AGENT)[0] == REFUSED
    events = "".join(p.read_text() for p in (proj / ".ddflow" / "events").glob("*.jsonl"))
    assert "Refused `" in events and "runner" in events


@pytest.mark.parametrize("surface", ["cli", "mcp"])
def test_a_job_runners_refusal_is_kept_once_under_its_own_guard(proj, surface):
    """B-refusal-inside-job-run-counted-twice: the outer command is not a second refusal."""
    if surface == "cli":
        assert run_cli(proj, "job", "run", "T1", "--", "git stash push", agent=AGENT)[0] == REFUSED
    else:
        call = {
            "name": "ddflow_job_run",
            "arguments": {"item": "T1", "command": "git stash push", "as_agent": AGENT},
        }
        reply = Server(proj).handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        )
        assert "ddflow refused" in json.dumps(reply)
    text = item_report(proj, item="T1").data["text"]
    lines = [line for line in text.splitlines() if "Refused `" in line]
    assert len(lines) == 1, text
    assert "refused by the test-runner guard: Refused `git stash push`" in lines[0]
    assert len(set(re.findall(r"RF[0-9a-f]{8}", lines[0]))) == 1
    kept = RF.store(proj).read()
    assert kept is None or list(kept.rows) == []


def test_an_unrecorded_runner_refusal_keeps_the_outer_note(proj, monkeypatch):
    """A best-effort guard write that failed must not turn one refusal into none."""

    def broken(*_args):
        raise OSError("read-only event log")

    monkeypatch.setattr(FB, "record", broken)
    call = {
        "name": "ddflow_job_run",
        "arguments": {"item": "T1", "command": "git stash push", "as_agent": AGENT},
    }
    reply = Server(proj).handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call})
    assert "ddflow refused" in json.dumps(reply)
    text = item_report(proj, item="T1").data["text"]
    lines = [line for line in text.splitlines() if "Refused `" in line]
    assert len(lines) == 1, text
    assert "Refused `ddflow_job_run" in lines[0]
    assert "Guard record unavailable" in lines[0]


def test_an_unmarked_refusal_is_not_assumed_to_be_recorded(proj):
    RN.note(proj, AGENT, "ddflow wrap", "ddflow refused `git stash push`: no guard wrote this")
    kept = RF.store(proj).read()
    assert kept is not None and len(list(kept.rows)) == 1
