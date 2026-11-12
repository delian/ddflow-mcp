"""Unattended permission profiles: verify says whether an agent will prompt and stall,
generate shows the allowlist diff, apply writes it only with consent."""

from __future__ import annotations

import dataclasses
import json

import pytest

from ddflow.services import harnessreg
from ddflow.services import permissions as P
from ddflow.services.harnessv2 import Autonomy

DESC = """
id = "acme"
rank = 1
family = "claude-code"
delta = "acme.md"
[mcp]
path = ".acme/mcp.json"
shape = "mcpServers"
[verified]
date = "2026-10-29"
sources = ["https://example.com"]
"""
FILES = '[autonomy]\nfiles = { ".acme/settings.json" = "json:permissions.allow" }\n'
FLAGS = '[autonomy]\nprofiles = { yolo = "--yes" }\n'
NONE = "[autonomy]\nnone = true\n"


def h(extra: str = ""):
    return harnessreg.parse(DESC + extra, "acme")


def test_a_descriptor_without_autonomy_is_unverified_not_ok(tmp_path):
    v = P.verify(tmp_path, h())
    assert v.state == "unverified" and "prompt for every tool call" in v.detail


def test_a_documented_absence_stalls(tmp_path):
    v = P.verify(tmp_path, h(NONE))
    assert v.state == "stalls" and P.STALL in v.detail


def test_launch_flags_are_ok_and_named(tmp_path):
    v = P.verify(tmp_path, h(FLAGS))
    assert v.state == "ok" and "--yes" in v.detail


def test_a_missing_allowlist_is_incomplete_and_lists_every_entry(tmp_path):
    v = P.verify(tmp_path, h(FILES))
    assert v.state == "incomplete"
    assert v.missing == {".acme/settings.json": P.wanted(h(FILES))}


def test_a_complete_allowlist_is_ok(tmp_path):
    (tmp_path / ".acme").mkdir()
    allow = list(P.wanted(h(FILES)))
    (tmp_path / ".acme/settings.json").write_text(json.dumps({"permissions": {"allow": allow}}))
    assert P.verify(tmp_path, h(FILES)).state == "ok"


def test_generate_keeps_what_is_there_and_adds_only_the_missing(tmp_path):
    (tmp_path / ".acme").mkdir()
    keep = {"theme": "dark", "permissions": {"allow": ["Bash(ls)"], "deny": ["Bash(rm *)"]}}
    (tmp_path / ".acme/settings.json").write_text(json.dumps(keep))
    new = P.generate(tmp_path, h(FILES))[".acme/settings.json"][1]
    doc = json.loads(new)
    assert doc["theme"] == "dark" and doc["permissions"]["deny"] == ["Bash(rm *)"]
    assert doc["permissions"]["allow"] == ["Bash(ls)", *P.wanted(h(FILES))]
    assert "+" in P.diff(P.generate(tmp_path, h(FILES)))


def test_generate_writes_nothing(tmp_path):
    P.generate(tmp_path, h(FILES))
    assert not (tmp_path / ".acme").exists()


def test_a_file_that_cannot_be_parsed_is_left_alone(tmp_path):
    (tmp_path / ".acme").mkdir()
    bad = tmp_path / ".acme/settings.json"
    bad.write_text("{not json")
    assert P.verify(tmp_path, h(FILES)).state == "unreadable"
    with pytest.raises(ValueError):
        P.generate(tmp_path, h(FILES))
    assert bad.read_text() == "{not json"


def test_apply_needs_the_operator_and_then_makes_it_ok(tmp_path):
    with pytest.raises(PermissionError):
        P.apply(tmp_path, h(FILES))
    assert not (tmp_path / ".acme").exists()
    assert P.apply(tmp_path, h(FILES), consent=True) == [".acme/settings.json"]
    assert P.verify(tmp_path, h(FILES)).state == "ok"
    assert P.generate(tmp_path, h(FILES)) == {}


def test_a_family_without_a_syntax_has_nothing_to_generate(tmp_path):
    other = harnessreg.parse(DESC.replace("claude-code", "other") + FILES, "acme")
    assert P.wanted(other) == () and P.generate(tmp_path, other) == {}


def test_an_empty_autonomy_section_stalls_not_ok(tmp_path):
    empty = dataclasses.replace(
        h(), autonomy=Autonomy()
    )  # the parser refuses this; code may build it
    assert P.verify(tmp_path, empty).state == "stalls"


def test_a_file_in_an_unknown_format_is_not_called_ok(tmp_path):
    v = P.verify(tmp_path, h('[autonomy]\nfiles = { "x.toml" = "toml:a" }\n'))
    assert v.state == "unverified"


def test_a_family_without_a_syntax_is_unverified_not_ok(tmp_path):
    other = harnessreg.parse(DESC.replace("claude-code", "other") + FILES, "acme")
    assert P.verify(tmp_path, other).state == "unverified"


def test_a_leaf_that_is_not_a_list_fails_closed_and_keeps_the_deny_rules(tmp_path):
    (tmp_path / ".acme").mkdir()
    keep = {"permissions": {"allow": "Bash(git *)", "deny": ["Bash(rm *)"]}}
    path = tmp_path / ".acme/settings.json"
    path.write_text(json.dumps(keep))
    assert P.verify(tmp_path, h(FILES)).state == "unreadable"
    with pytest.raises(ValueError):
        P.generate(tmp_path, h(FILES))
    assert json.loads(path.read_text()) == keep


def test_a_path_through_a_value_that_is_not_a_table_fails_closed(tmp_path):
    (tmp_path / ".acme").mkdir()
    path = tmp_path / ".acme/settings.json"
    path.write_text(json.dumps({"permissions": "ask"}))
    assert P.verify(tmp_path, h(FILES)).state == "unreadable"
    with pytest.raises(ValueError):
        P.generate(tmp_path, h(FILES))
    assert json.loads(path.read_text()) == {"permissions": "ask"}


def test_a_json_file_beside_one_in_an_unknown_format_is_not_called_ok(tmp_path):
    (tmp_path / ".acme").mkdir()
    allow = list(P.wanted(h(FILES)))
    (tmp_path / ".acme/settings.json").write_text(json.dumps({"permissions": {"allow": allow}}))
    mixed = '[autonomy]\nfiles = { ".acme/settings.json" = "json:permissions.allow", "x.toml" = "toml:a" }\n'
    assert P.verify(tmp_path, h(mixed)).state == "unverified"


def test_an_explicit_null_allowlist_is_an_empty_one(tmp_path):
    (tmp_path / ".acme").mkdir()
    (tmp_path / ".acme/settings.json").write_text(json.dumps({"permissions": {"allow": None}}))
    assert P.verify(tmp_path, h(FILES)).state == "incomplete"
    new = P.generate(tmp_path, h(FILES))[".acme/settings.json"][1]
    assert json.loads(new)["permissions"]["allow"] == list(P.wanted(h(FILES)))
