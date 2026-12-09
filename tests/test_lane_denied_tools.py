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
