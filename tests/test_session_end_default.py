"""B-brief-says-session-end-without-id: `ddflow session end` ends the caller's own open session.

The brief tells every lane to finish with `ddflow session end` and to run the command it names for
a dirty file, then to run it again. The command refused to start without an id a lane does not know,
said nothing of a dirty file and exited 0 where the end was refused.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli_here
from _templates import installed_project
from conftest import run_cli
from helpers import git, rpc_call, tool_json

from ddflow.api import knowledge as K
from ddflow.infra.log import EventLog

ME = "lane-one"


@pytest.fixture
def proj(repo, monkeypatch):
    """A committed project; the environment names no conversation of a harness."""
    from ddflow.services import harnessreg as HR

    for name in ("DDFLOW_SESSION_ID", "DDFLOW_AGENT", "CLAUDECODE", *HR.session_env_vars()):
        monkeypatch.delenv(name, raising=False)
    return installed_project(repo)


def _start(repo: Path, agent: str = ME) -> str:
    return K.session_start(repo, agent=agent).data["session"]


def _ends(repo: Path) -> list[str]:
    return [e.subject for e in EventLog(repo, "reader").read_all() if e.kind == "session.ended"]


def test_without_an_id_the_callers_open_session_ends(proj):
    other, mine = _start(proj, "lane-two"), _start(proj)
    code, out, err = run_cli(proj, "--agent", ME, "session", "end", "--summary", "done")
    assert code == 0, err
    assert f"ended {mine}\n" in out
    assert _ends(proj) == [mine] != [other], "its own session, never another agent's"


def test_the_second_end_of_the_brief_commits_and_opens_nothing(proj):
    _start(proj)
    assert run_cli(proj, "--agent", ME, "session", "end")[0] == 0
    EventLog(proj, ME).append("task.added", "T1", {"title": "t", "globs": []})
    code, out, err = run_cli(proj, "--agent", ME, "session", "end")
    assert code == 0, err
    assert "no open session" in out and len(_ends(proj)) == 1
    events = EventLog(proj, "reader").read_all()
    assert len([e for e in events if e.kind == "session.started"]) == 1
    assert git(proj, "status", "--porcelain", "--", ".ddflow/events") == ""


def _own_item(repo) -> None:
    """The caller works on an item that writes the project's config, and lets it go."""
    line = ("task", "add", "T7", "--title", "tune", "--globs", ".ddflow/config.toml")
    for args in (line, ("claim", "T7", "--no-worktree"), ("release", "T7")):
        assert run_cli(repo, "--agent", ME, *args)[0] == 0, args


def test_the_end_names_a_dirty_file_and_the_command_for_it(proj):
    _start(proj)
    _own_item(proj)
    cfg = proj / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "# mine\n", encoding="utf-8")
    _code, out, _err = run_cli(proj, "--agent", ME, "session", "end")
    assert "event log committed as" in out
    assert "git commit -m 'WIP' -- ':(literal).ddflow/config.toml'" in out


@pytest.mark.parametrize("door", ["json", "mcp"])
def test_a_program_that_ends_its_session_is_told_the_same(proj, door):
    from ddflow.surfaces.mcp import Server

    mine = _start(proj)
    _own_item(proj)
    cfg = proj / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "# mine\n", encoding="utf-8")
    if door == "json":
        got = json.loads(run_cli(proj, "--json", "--agent", ME, "session", "end")[1])
    else:
        got = tool_json(rpc_call(Server(proj), "ddflow_session", as_agent=ME, action="end"))
    assert got["session"] == mine and got["events_committed"], got
    assert "git commit -m 'WIP' -- ':(literal).ddflow/config.toml'" in got["dirty_files"]
    assert "events_note" not in got, "a key only where there is something to say"


def test_a_refused_end_is_not_reported_as_done(proj, monkeypatch):
    from ddflow.services import session_mail as SM

    def refuse(_self, _sid):
        raise SM.Refusal("only the registered caller can close its session inbox")

    sid = _start(proj)
    monkeypatch.setattr(SM.Directory, "check_close", refuse)
    code, out, err = run_cli_here(proj, "--agent", ME, "session", "end", sid)
    assert code == 3 and "only the registered caller" in err and "ended" not in out
    assert _ends(proj) == []


@pytest.mark.parametrize("tool", ["ddflow_session_end", "ddflow_session"])
def test_mcp_needs_no_id_either(proj, tool):
    from ddflow.surfaces.mcp import Server

    mine = _start(proj)
    action = {"action": "end"} if tool == "ddflow_session" else {}
    got = rpc_call(Server(proj), tool, as_agent=ME, **action)
    assert not got.get("isError"), got
    assert _ends(proj) == [mine]
