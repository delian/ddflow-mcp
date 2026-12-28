"""`ddflow agent-settings FILE --from NEWFILE`: an agent changes agent settings with the operator's
approval of exactly that change; a person at once (Ba1311e7ec3, operator decision D76f85e03b4)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from test_config_guard_operator import _answer

from ddflow.api import agent_settings
from ddflow.core.outcome import FAIL, NOTHING, OK, REFUSED

SETTINGS = ".claude/settings.json"


@pytest.fixture
def proj(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home/.claude").mkdir(parents=True)
    installed_project(repo)
    (repo / ".claude").mkdir(exist_ok=True)
    (repo / SETTINGS).write_text('{"model": "a"}\n')
    return repo


@pytest.fixture
def new(tmp_path: Path) -> Path:
    path = tmp_path / "new.json"
    path.write_text('{"model": "b"}\n')
    return path


def _set(proj, file, new, *extra, agent="lane-a"):
    who = ("--agent", agent) if agent else ()
    code, out, err = run_cli(proj, *who, "agent-settings", file, "--from", str(new), *extra)
    return code, out + err


def _ask(proj, file, new, *extra):
    code, said = _set(proj, file, new, "--approval", "request", *extra)
    asked = re.search(r"approval (Q[0-9a-f]+) requested", said)
    assert code == REFUSED and asked, said
    return asked[1]


def test_an_agent_needs_the_operators_approval_and_it_is_for_one_change(proj, new):
    code, said = _set(proj, SETTINGS, new)
    assert code == REFUSED and "--approval request" in said, said
    asked = _ask(proj, SETTINGS, new, "--reason", "newer model")
    shown = run_cli(proj, "approvals", "show", asked)[1]
    assert SETTINGS in shown and '-{"model": "a"}' in shown and '+{"model": "b"}' in shown, shown
    assert _set(proj, SETTINGS, new, "--approval", asked)[0] == REFUSED  # not answered yet
    _answer(proj, asked)
    assert "a" in (proj / SETTINGS).read_text()
    code, said = _set(proj, SETTINGS, new, "--approval", asked)
    assert code == OK and json.loads((proj / SETTINGS).read_text()) == {"model": "b"}, said
    (proj / SETTINGS).write_text('{"model": "a"}\n')
    assert _set(proj, SETTINGS, new, "--approval", asked)[0] == REFUSED, "one approval, one write"


@pytest.mark.parametrize("which", ["new", "old"])
def test_an_approval_does_not_cover_another_content(proj, new, which):
    asked = _ask(proj, SETTINGS, new)
    _answer(proj, asked)
    (new if which == "new" else proj / SETTINGS).write_text('{"model": "c"}\n')
    before = (proj / SETTINGS).read_text()
    assert _set(proj, SETTINGS, new, "--approval", asked)[0] == REFUSED
    assert (proj / SETTINGS).read_text() == before


def test_a_persons_run_writes_at_once(proj, new):
    code, said = _set(proj, SETTINGS, new, agent="")
    assert code == OK and "wrote" in said, said
    assert _set(proj, SETTINGS, new, agent="")[0] == NOTHING


def test_the_home_folders_settings_go_the_same_way(proj, new, tmp_path):
    asked = _ask(proj, "~/.claude/settings.json", new)
    _answer(proj, asked)
    assert _set(proj, "~/.claude/settings.json", new, "--approval", asked)[0] == OK
    assert (tmp_path / "home/.claude/settings.json").read_text() == new.read_text()


def test_a_secret_in_the_change_is_not_shown(proj, new):
    new.write_text('{"env": {"MY_API_KEY": "plain-words-only"}, "x": 1}\n')
    asked = _ask(proj, SETTINGS, new)
    shown = run_cli(proj, "approvals", "show", asked)[1]
    assert "MY_API_KEY" in shown and "plain-words-only" not in shown, shown
    log = "".join(p.read_text() for p in (proj / ".ddflow/events").glob("*.jsonl"))
    assert "plain-words-only" not in log


def test_what_would_break_every_agent_is_refused_and_not_asked(proj, new):
    new.write_text("{ not json")
    code, said = _set(proj, SETTINGS, new, "--approval", "request")
    assert code == REFUSED and "not valid JSON" in said and "requested" not in said, said


@pytest.mark.parametrize("before", [None, "", "  \n"])
def test_a_first_content_has_to_be_valid_too(proj, new, before):
    path = proj / SETTINGS
    path.unlink() if before is None else path.write_text(before)
    new.write_text("{ not json")
    code, said = _set(proj, SETTINGS, new, agent="")
    assert code == REFUSED and "not valid JSON" in said, said


def test_a_file_with_comments_can_still_be_changed(proj, new):
    (proj / SETTINGS).write_text('{"a": 1} // mine\n')
    new.write_text('{"a": 2} // mine\n')
    assert _set(proj, SETTINGS, new, agent="")[0] == OK


def test_a_file_that_changes_while_the_approval_is_judged_is_not_overwritten(
    proj, new, monkeypatch
):
    asked = _ask(proj, SETTINGS, new)
    _answer(proj, asked)
    real = agent_settings.CN.operator_gate

    def meanwhile(*args, **kw):
        got = real(*args, **kw)
        (proj / SETTINGS).write_text('{"model": "somebody else"}\n')
        return got

    monkeypatch.setattr(agent_settings.CN, "operator_gate", meanwhile)
    out = agent_settings.write_agent_settings(
        proj, SETTINGS, str(new), approval=asked, agent="lane-a"
    )
    assert out.exit == REFUSED and "changed" in out.reason
    assert "somebody else" in (proj / SETTINGS).read_text()


def test_a_write_that_fails_is_said(proj, new, monkeypatch):
    def full(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(agent_settings.fsio, "replace_text", full)
    out = agent_settings.write_agent_settings(proj, SETTINGS, str(new))
    assert out.exit == FAIL and "No space left" in out.reason


def test_other_files_are_not_this_commands(proj, new):
    for file in ("README.md", "../x/.claude/settings.json", ".ddflow/config.toml"):
        code, said = _set(proj, file, new)
        assert code == FAIL and "no agent settings" in said, said
    code, said = _set(proj, SETTINGS, proj / "nowhere.json")
    assert code == FAIL and "cannot read" in said, said
