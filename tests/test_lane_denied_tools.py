"""A managed lane may not call a tool a descriptor lists in `[hooks] lane_denied_tools` (kilo's
schedule_wakeup: a headless run does not resume on it, so the item is stranded). The names are
descriptor data; the guard has no agent name. No agent, no network."""

from __future__ import annotations

import io
import json

from ddflow.services import harnessreg
from ddflow.services.swarm import lanehooks_check as LC


def test_the_kilo_descriptor_declares_the_wakeup_tool():
    assert "schedule_wakeup" in LC.lane_denied_tools()
    assert "schedule_wakeup" not in LC.SHELL_TOOLS  # a name in data, none in the guard


def test_a_denied_tool_is_refused_with_the_way_to_wait():
    code, msg = LC.denied_tool_verdict({"tool_name": "Schedule_Wakeup", "tool_input": {}})
    assert code == LC.REFUSE and "ddflow wait" in msg and "ddflow complete" in msg


def test_other_tools_and_odd_payloads_are_allowed():
    assert LC.denied_tool_verdict({"tool_name": "bash", "tool_input": {"command": "ls"}}) == (0, "")
    assert LC.denied_tool_verdict({}) == (0, "")
    assert LC.denied_tool_verdict("x") == (0, "")


def test_the_names_come_from_descriptors_not_from_the_guard(monkeypatch):
    from types import SimpleNamespace as NS

    fake = [NS(hooks=NS(lane_denied_tools=("nap_tool",)))]
    monkeypatch.setattr(harnessreg, "load", lambda *a, **k: fake)
    assert LC.lane_denied_tools() == frozenset({"nap_tool"})
    assert LC.denied_tool_verdict({"tool_name": "nap_tool"})[0] == LC.REFUSE
    assert LC.denied_tool_verdict({"tool_name": "schedule_wakeup"}) == (0, "")


def test_main_exits_2_for_a_denied_tool_before_any_lease_check(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"tool_name": "schedule_wakeup"})))
    rc = LC.main(["--repo", str(tmp_path), "--agent", "lane-x"])
    assert rc == 2 and "not available to a lane" in capsys.readouterr().err
