"""Which agent settings are settled: what ddflow wrote, a person kept or the operator approved. A
lane's merge that brings others needs approval, and doctor names those in force (Q4287e32211)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import git
from test_config_guard_operator import _answer

import ddflow.api as A
from ddflow.api.setup import setup
from ddflow.core.outcome import FAIL, NOTHING, OK, REFUSED
from ddflow.services import agent_settings_record as REC
from ddflow.services import forbidden_settings

SETTINGS = ".claude/settings.json"
NOTE = "agent settings changed"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    (h / ".claude").mkdir(parents=True)
    (h / SETTINGS).write_text('{"model": "x"}\n')
    monkeypatch.setenv("HOME", str(h))
    return h


@pytest.fixture
def proj(repo: Path, home: Path) -> Path:
    installed_project(repo)
    assert setup(repo, A.Adoption(agents="claude"), agent="lane-a").exit == OK
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-verify", "-m", "adopted")
    assert REC.note(repo) == ""  # the first look takes what is there
    return repo


def _set(where: Path, *extra: str, agent: str = "lane-a", source: str = SETTINGS):
    who = ("--agent", agent) if agent else ()
    code, out, err = run_cli(where, *who, "agent-settings", SETTINGS, "--from", source, *extra)
    return code, out + err


def _model(path: Path, name: str) -> None:
    data = json.loads((path / SETTINGS).read_text())
    (path / SETTINGS).write_text(json.dumps({**data, "model": name}, indent=2) + "\n")


# --- doctor ----------------------------------------------------------------------------------


def test_a_change_past_the_hook_is_noted_and_is_no_problem(proj, home):
    _model(proj, "z")
    (home / ".claude.json").write_text("{}")
    said = REC.note(proj)
    assert NOTE in said and SETTINGS in said and str(home / ".claude.json") in said, said
    code, out, err = run_cli(proj, "doctor")
    assert NOTE in out + err
    (proj / SETTINGS).write_text(git(proj, "show", f"HEAD:{SETTINGS}") + "\n")
    (home / ".claude.json").unlink()
    assert REC.note(proj) == "" and run_cli(proj, "doctor")[0] == code, "a note never fails doctor"


@pytest.mark.parametrize("agent", ["lane-a", ""], ids=["agent", "person"])
def test_what_ddflow_writes_is_settled(proj, agent):
    assert setup(proj, A.Adoption(agents="cursor"), agent=agent).exit == OK
    assert A.hooks(proj, action="install", claude=True, agent=agent).exit == OK
    reg = A.Registration(ids="codeguide", force=True)
    assert A.companions_add(proj, reg, agent=agent).exit == OK
    assert REC.note(proj) == ""


def test_ddflows_write_over_an_unsettled_change_does_not_settle_it(proj):
    """An agent must not get its own edit accepted by running `ddflow adopt` after it."""
    data = json.loads((proj / SETTINGS).read_text())
    (proj / SETTINGS).write_text(
        json.dumps({"model": "mine", **{k: v for k, v in data.items() if k != "hooks"}})
    )
    assert A.hooks(proj, action="install", claude=True, agent="lane-a").exit == OK
    assert "SessionStart" in (proj / SETTINGS).read_text()
    assert SETTINGS in REC.note(proj)


def test_a_person_settles_a_change_with_the_command(proj):
    _model(proj, "mine")
    code, said = _set(proj, agent="")
    assert code == OK and REC.note(proj) == "", said
    assert _set(proj, agent="")[0] == NOTHING


def test_an_agent_settles_nothing_without_approval(proj):
    _model(proj, "z")
    code, said = _set(proj)
    assert code == REFUSED and "--approval request" in said and SETTINGS in REC.note(proj), said
    code, said = _set(proj, "--approval", "request")
    asked = re.search(r"approval (Q[0-9a-f]+) requested", said)[1]
    _answer(proj, asked)
    assert _set(proj, "--approval", asked)[0] == OK and REC.note(proj) == ""


def test_an_agent_may_not_write_the_record_itself(proj):
    rel = str(REC.path_of(proj).relative_to(proj))
    for words in (["rm", rel], ["cp", "/tmp/x", rel], ["rm", "-rf", ".ddflow/local"]):
        assert forbidden_settings.refusal(words, proj, (str(proj),), set()), words
    said = forbidden_settings.tool_problem(proj, {"content": "{}"}, [rel], proj)
    assert said
    (proj / "x.json").write_text("{}")
    code, out, err = run_cli(proj, "agent-settings", rel, "--from", "x.json")
    assert code == FAIL and "no agent settings" in out + err


def test_a_record_that_cannot_be_read_is_said(proj):
    REC.path_of(proj).write_text("{ not json")
    assert "cannot be read" in REC.note(proj)


def test_another_home_is_taken_as_it_is_the_first_time(proj, tmp_path, monkeypatch):
    lane = tmp_path / "lane-home"
    (lane / ".claude").mkdir(parents=True)
    (lane / SETTINGS).write_text("{}")
    monkeypatch.setenv("HOME", str(lane))
    assert REC.note(proj) == ""
    (lane / SETTINGS).write_text('{"a": 1}')
    assert str(lane / SETTINGS) in REC.note(proj)


# --- a lane's merge --------------------------------------------------------------------------


@pytest.fixture
def lane(proj: Path) -> Path:
    assert run_cli(proj, "phase", "add", "P1", "--title", "p")[0] == OK
    assert (
        run_cli(proj, "task", "add", "T1", "--phase", "P1", "--title", "t", "--globs", "**")[0]
        == OK
    )
    code, out, err = run_cli(proj, "--agent", "lane-a", "claim", "T1")
    assert code == OK, out + err
    return Path(re.search(r"worktree:? (\S+)", out)[1])


def _commit(tree: Path) -> None:
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "--no-verify", "-m", "work")


def _merge(proj: Path, agent: str = "lane-a"):
    who = ("--agent", agent) if agent else ()
    code, out, err = run_cli(proj, *who, "merge", "T1")
    return code, out + err


def test_a_merge_that_changes_settings_needs_approval_of_that_content(proj, lane):
    (lane / "a.py").write_text("x = 1\n")
    _model(lane, "z")
    _commit(lane)
    code, said = _merge(proj)
    assert code == REFUSED and SETTINGS in said and "ddflow agent-settings" in said, said
    assert "z" not in json.loads((proj / SETTINGS).read_text()).values()
    _code, said = _set(lane, "--approval", "request")
    asked = re.search(r"approval (Q[0-9a-f]+) requested", said)[1]
    shown = run_cli(proj, "approvals", "show", asked)[1]
    assert '+  "model": "z"' in shown, shown
    _answer(proj, asked)
    code, said = _set(lane, "--approval", asked)
    assert code == OK, said
    assert "z" not in json.loads((proj / SETTINGS).read_text()).values(), "only the merge lands it"
    code, said = _merge(proj)
    assert code == OK, said
    assert json.loads((proj / SETTINGS).read_text())["model"] == "z" and REC.note(proj) == ""


def test_an_approval_does_not_cover_a_later_change_of_the_lane(proj, lane):
    _model(lane, "z")
    _code, said = _set(lane, "--approval", "request")
    asked = re.search(r"approval (Q[0-9a-f]+) requested", said)[1]
    _answer(proj, asked)
    assert _set(lane, "--approval", asked)[0] == OK
    _model(lane, "other")
    _commit(lane)
    assert _merge(proj)[0] == REFUSED


def test_what_ddflow_wrote_in_the_lane_merges_without_a_question(proj, lane):
    code, out, err = run_cli(lane, "--agent", "lane-a", "adopt", "--agents", "cursor")
    assert code == OK, out + err
    _commit(lane)
    code, said = _merge(proj)
    assert code == OK and (proj / ".cursor/mcp.json").is_file(), said


def test_a_merge_that_leaves_settings_alone_is_not_asked(proj, lane):
    (lane / "a.py").write_text("x = 1\n")
    _commit(lane)
    assert _merge(proj)[0] == OK


def test_a_persons_merge_is_not_held_and_settles_it(proj, lane):
    _model(lane, "z")
    _commit(lane)
    assert run_cli(proj, "--agent", "lane-a", "release", "T1")[0] == OK
    code, said = _merge(proj, agent="")
    assert code == OK and REC.note(proj) == "", said


def test_a_lane_that_deletes_settings_is_refused(proj, lane):
    (lane / ".mcp.json").unlink()
    _commit(lane)
    code, said = _merge(proj)
    assert code == REFUSED and ".mcp.json" in said, said
