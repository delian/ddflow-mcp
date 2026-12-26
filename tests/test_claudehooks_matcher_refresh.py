"""An old PreToolUse matcher is named, and widened by a person alone (B1704d29093)."""

from __future__ import annotations

import json

import pytest
from conftest import run_cli

from ddflow.services import claudehooks as CH

SETTINGS = ".claude/settings.json"
WRITES = ("Edit", "Write", "MultiEdit", "NotebookEdit")


@pytest.fixture
def proj(repo, monkeypatch):
    for name in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(name, raising=False)
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "hooks", "install", "--claude")[0] == 0
    return repo


def _groups(repo):
    return json.loads((repo / SETTINGS).read_text())["hooks"]["PreToolUse"]


def _set(repo, groups):
    data = json.loads((repo / SETTINGS).read_text())
    data["hooks"]["PreToolUse"] = groups
    (repo / SETTINGS).write_text(json.dumps(data, indent=2))


def _old(repo, *others, matcher="Bash"):
    """The hook as a ddflow from before the write check left it."""
    ours = _groups(repo)[0]["hooks"]
    _set(repo, [{"matcher": matcher, "hooks": [*ours, *others]}])


def _said(repo, *words, **kw):
    code, out, err = run_cli(repo, *words, **kw)
    return code, " ".join((out + err).split())


def test_status_and_doctor_name_what_is_not_checked(proj):
    for words in (("hooks", "status"), ("doctor",)):
        assert "not asked about" not in _said(proj, *words)[1]
    _old(proj)
    for words in (("hooks", "status"), ("doctor",)):
        said = _said(proj, *words)[1]
        assert "not asked about Edit, Write, MultiEdit, NotebookEdit" in said, said[-1500:]
        assert "ddflow hooks install --claude" in said


def test_a_persons_install_widens_it(proj):
    _old(proj)
    code, said = _said(proj, "hooks", "install", "--claude")
    assert code == 0 and "asked about" in said, said
    assert _groups(proj)[0]["matcher"] == CH.PRETOOL_MATCHER
    assert "not asked about" not in _said(proj, "hooks", "status")[1]


@pytest.mark.parametrize("how", ["flag", "environment"])
def test_an_agents_install_leaves_it_and_says_so(proj, monkeypatch, how):
    _old(proj)
    if how == "environment":
        monkeypatch.setenv("CLAUDECODE", "1")
    kw = {"agent": "lane-a"} if how == "flag" else {}
    code, said = _said(proj, "hooks", "install", "--claude", **kw)
    assert code == 0 and "not asked about Edit" in said and "person" in said, said
    assert _groups(proj)[0]["matcher"] == "Bash"


def test_the_brief_of_an_old_hook_does_not_send_an_agent_to_install_it(proj):
    """Only the command is ddflow's to refresh by itself: the drift line stays about versions."""
    _old(proj)
    assert "older than ddflow" not in _said(proj, "doctor")[1]


def test_the_operators_other_hooks_keep_their_matcher(proj):
    theirs = {"type": "command", "command": "echo theirs"}
    _old(proj, theirs)
    assert _said(proj, "hooks", "install", "--claude")[0] == 0
    first, second = _groups(proj)
    assert first == {"matcher": "Bash", "hooks": [theirs]}
    assert set(WRITES) < set(second["matcher"].split("|")) and len(second["hooks"]) == 1


@pytest.mark.parametrize("matcher", ["", "*", ".*", "Bash|Edit|Write|MultiEdit|NotebookEdit|Task"])
def test_a_wider_matcher_of_the_operators_own_is_left(proj, matcher):
    _old(proj, matcher=matcher)
    assert "not asked about" not in _said(proj, "hooks", "status")[1]
    assert _said(proj, "hooks", "install", "--claude")[0] == 0
    assert _groups(proj)[0]["matcher"] == matcher


@pytest.mark.parametrize("broken", ["[", "("])
def test_a_matcher_that_is_no_pattern_is_replaced_not_kept(proj, broken):
    _old(proj, matcher=broken)
    assert "not asked about Bash, Edit" in _said(proj, "hooks", "status")[1]
    assert _said(proj, "hooks", "install", "--claude")[0] == 0
    assert _groups(proj)[0]["matcher"] == CH.PRETOOL_MATCHER
    assert "not asked about" not in _said(proj, "hooks", "status")[1]


def test_the_projects_own_write_tools_count(proj):
    assert run_cli(proj, "config", "locks.write_tools", '["mcp__fs__write"]')[0] == 0
    assert "mcp__fs__write" in _said(proj, "hooks", "status")[1]
    assert _said(proj, "hooks", "install", "--claude")[0] == 0
    assert "not asked about" not in _said(proj, "hooks", "status")[1]


def test_a_settings_file_that_cannot_be_read_is_its_own_finding(proj):
    (proj / SETTINGS).write_text("{ torn")
    assert "not asked about" not in _said(proj, "hooks", "status")[1]
