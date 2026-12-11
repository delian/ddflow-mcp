"""A managed lane may not call a tool a descriptor lists in `[hooks] lane_denied_tools` (kilo's
schedule_wakeup: a headless run does not resume on it, so the item is stranded). The names are
descriptor data; the guard has no agent name. No agent, no network."""

from __future__ import annotations

import io
import json

from ddflow.services import harnessreg
from ddflow.services.swarm import lanehooks_check as LC


def test_the_kilo_descriptor_declares_the_wakeup_tool_for_its_own_lanes_only():
    assert "schedule_wakeup" in LC.lane_denied_tools("kilo")
    assert "schedule_wakeup" not in LC.lane_denied_tools("claude")
    assert LC.lane_denied_tools("") == frozenset()  # an unknown harness: no denial
    assert "schedule_wakeup" not in LC.SHELL_TOOLS  # a name in data, none in the guard


def test_a_denied_tool_is_refused_with_the_way_to_wait():
    code, msg = LC.denied_tool_verdict({"tool_name": "Schedule_Wakeup"}, "kilo")
    assert code == LC.REFUSE and "ddflow wait" in msg and "ddflow complete" in msg


def test_other_tools_other_harnesses_and_odd_payloads_are_allowed():
    ok = (0, "")
    assert (
        LC.denied_tool_verdict({"tool_name": "bash", "tool_input": {"command": "ls"}}, "kilo") == ok
    )
    assert LC.denied_tool_verdict({"tool_name": "schedule_wakeup"}, "claude") == ok
    assert LC.denied_tool_verdict({"tool_name": "schedule_wakeup"}) == ok
    assert LC.denied_tool_verdict({}, "kilo") == ok
    assert LC.denied_tool_verdict("x", "kilo") == ok


def test_the_names_come_from_descriptors_not_from_the_guard(monkeypatch):
    from types import SimpleNamespace as NS

    fake = NS(hooks=NS(lane_denied_tools=("nap_tool",)))
    monkeypatch.setattr(harnessreg, "get", lambda h, *a, **k: fake if h == "x" else None)
    assert LC.lane_denied_tools("x") == frozenset({"nap_tool"})
    assert LC.denied_tool_verdict({"tool_name": "nap_tool"}, "x")[0] == LC.REFUSE
    assert LC.denied_tool_verdict({"tool_name": "nap_tool"}, "y") == (0, "")


def test_main_refuses_a_denied_tool_for_its_harness_and_allows_it_elsewhere(
    tmp_path, monkeypatch, capsys
):
    call = json.dumps({"tool_name": "schedule_wakeup"})
    monkeypatch.setattr("sys.stdin", io.StringIO(call))
    rc = LC.main(["--repo", str(tmp_path), "--agent", "lane-x", "--harness", "kilo"])
    assert rc == 2 and "not available to a lane" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO(call))
    assert LC.main(["--repo", str(tmp_path), "--agent", "lane-x", "--harness", "claude"]) == 0
    assert "not available to a lane" not in capsys.readouterr().err


def test_the_check_argv_carries_the_harness_so_the_guard_scopes_the_list(tmp_path):
    from ddflow.services.swarm import lanehooks as LH

    assert "--harness=kilo" in LH.check_argv(tmp_path, "lane-x", None, "kilo")
    assert not any(a.startswith("--harness") for a in LH.check_argv(tmp_path, "lane-x"))


def test_the_harness_question_tools_are_denied_with_the_command_that_reaches_the_operator():
    """HYB-question-relay: nobody sees a question tool in a headless run, so the lane is sent to
    the command that files one."""
    for harness, tool in (
        ("kilo", "question"),
        ("opencode", "question"),
        ("claude", "AskUserQuestion"),
    ):
        code, msg = LC.denied_tool_verdict({"tool_name": tool}, harness)
        assert code == LC.REFUSE and "ddflow approvals question" in msg, harness
        assert LC.denied_tool_verdict({"tool_name": tool}) == (0, ""), "only a lane's own harness"


def test_a_settings_hook_is_sent_the_denied_tools(tmp_path):
    """A hook with a tool matcher only sees what it matches: a denied tool it never sees runs."""
    import re

    from ddflow.services.swarm import lanehooks as LH

    (tmp_path / ".ddflow").mkdir()
    home = tmp_path / "home"
    strength = LH.Strength("claude", "prevent", "settings-arg", "documented", "")
    plan = LH._plan(strength, home, tmp_path, "lane-x", tmp_path / "wt")
    (text,) = plan.files.values()
    matcher = json.loads(text)["hooks"]["PreToolUse"][0]["matcher"]
    assert re.search(matcher, "AskUserQuestion") and not re.search(matcher, "Read")
