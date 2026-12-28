"""A `~` in a reviewer's `api_key_file` is the operator's home, also in a launched lane, whose own HOME
is private (Bbc496976b2; the operator: "Resolve ~ to the operator's home", Q69436f76f6)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.services import lane_headless as LH
from ddflow.services import review_keys as RK
from ddflow.services.lanes import endpoint as EP

FAKE = "sk-fake-Bbc496976b2"


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """The operator's home with a key file, and the private home this process (a lane) has."""
    operator, lane = tmp_path / "operator", tmp_path / "lane"
    for home in (operator, lane):
        home.mkdir()
    key = operator / "me.key"
    key.write_text(FAKE + "\n")
    key.chmod(0o600)
    monkeypatch.setenv("HOME", str(lane))
    monkeypatch.setenv("DDFLOW_OPERATOR_HOME", str(operator))
    return operator, lane


def test_a_lane_finds_the_operators_key_file(homes):
    assert RK.resolve_key("", "~/me.key").value == FAKE
    assert RK.status("", "~/me.key") == "file ~/me.key"
    assert EP.resolve_key(EP.Endpoint("r", "http://h", "m", "", api_key_file="~/me.key")).value


def test_so_does_the_question_asked_for_a_lane_before_it_starts(homes):
    operator, lane = homes
    env = {"HOME": str(lane), "DDFLOW_OPERATOR_HOME": str(operator)}
    assert RK.resolve_key("", "~/me.key", environ=env).value == FAKE
    assert not RK.resolve_key("", "~/me.key", environ={"HOME": str(lane)}), "none is guessed"


def test_the_environment_judged_before_a_launch_names_the_operators_home(homes):
    """Else the preflight would refuse a lane whose key is there."""
    _operator, lane = homes
    spec = LH.LaunchSpec(name="l", argv=["true"], cwd=lane, home=lane)
    env = LH.preview_env(spec, {})
    assert env["HOME"] == str(lane)
    assert RK.resolve_key("", "~/me.key", environ=env).value == FAKE


def test_a_file_in_the_lanes_own_home_is_not_taken_for_it(homes):
    _operator, lane = homes
    (lane / "other.key").write_text("sk-fake-planted")
    (lane / "other.key").chmod(0o600)
    got = RK.resolve_key("", "~/other.key")
    assert not got and "does not exist" in got.reason


@pytest.mark.parametrize("mode", [0o644, 0o660, 0o604])
def test_the_key_file_is_held_to_the_same_rules(homes, mode):
    operator, _lane = homes
    (operator / "me.key").chmod(mode)
    got = RK.resolve_key("", "~/me.key")
    assert not got and "chmod 600" in got.reason and FAKE not in got.reason


def test_a_file_of_another_user_is_refused_there_too(homes, monkeypatch):
    monkeypatch.setattr(RK.os, "geteuid", lambda: 12345)
    got = RK.resolve_key("", "~/me.key")
    assert not got and "not owned by the current user" in got.reason


def test_without_a_lane_it_is_this_users_home(homes, monkeypatch):
    operator, _lane = homes
    monkeypatch.delenv("DDFLOW_OPERATOR_HOME")
    monkeypatch.setenv("HOME", str(operator))
    assert RK.resolve_key("", "~/me.key").value == FAKE
    assert RK.resolve_key("", str(Path(operator) / "me.key")).value == FAKE
