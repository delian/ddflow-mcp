"""A completable background orchestration loop declares its keepalive mechanism.

Regression for Bbc611c0165. A lane that self-schedules a resume and then returns a final
result loses that wakeup at turn completion; without another keepalive its claim lease
lapses and the item becomes INTERRUPTED. The loop primitive keeps the lane alive when it
is ``self-paced-command`` or ``second-window``. A completable loop instead names an
``orchestration.keepalive`` record.

Kilo retains the factual ``background-subagents``/``session-goal`` mechanism for ordinary
``implement`` lanes, but no longer emits a dedicated orchestrator. opencode retains its
``subtask`` loop as the other shipped session-goal example.
"""

from __future__ import annotations

import pytest
from lanes_fixture import T0, build_inputs, multi_lane

from ddflow.services import fleet as FL
from ddflow.services import harnessreg
from ddflow.services import lanes as LN
from ddflow.services.harnessreg import DescriptorError, parse
from ddflow.services.lanes import states as S

BASE = """
id = "acme"
rank = 1
family = "acme"
delta = "acme.md"
[mcp]
path = ".acme/mcp.json"
shape = "mcpServers"
[verified]
date = "2026-10-29"
sources = ["https://example.com"]
"""


def p(extra: str = ""):
    return parse(BASE + extra, "acme")


class TestCompletableLoopNeedsKeepalive:
    @pytest.mark.parametrize("loop", ["background-subagents", "subtask"])
    def test_a_completable_loop_without_a_keepalive_is_refused(self, loop):
        with pytest.raises(DescriptorError, match="keepalive"):
            p(f'[orchestration]\nloop = "{loop}"\nwait = "background + ddflow wait"\n')

    def test_a_completable_loop_names_how_it_stays_alive(self):
        h = p(
            """
[orchestration]
loop = "background-subagents"
keepalive = "session-goal"
wait = "background process + ddflow wait"
"""
        )
        assert h.orchestration.keepalive == "session-goal"

    @pytest.mark.parametrize("loop", ["self-paced-command", "second-window"])
    def test_a_self_keeping_loop_is_its_own_keepalive(self, loop):
        # A self-paced command / second window runs until it stops itself; it never
        # completes early, so it needs no separate keepalive named.
        h = p(f'[orchestration]\nloop = "{loop}"\nwait = "background + ddflow wait"\n')
        assert h.orchestration.keepalive == ""

    def test_a_keepalive_must_be_a_known_primitive(self):
        with pytest.raises(DescriptorError, match="keepalive"):
            p(
                """
[orchestration]
loop = "background-subagents"
keepalive = "magic"
wait = "background process + ddflow wait"
"""
            )

    def test_the_shipped_kilo_and_opencode_name_session_goal(self):
        shipped = {h.id: h for h in harnessreg.load()}
        for aid, loop in (("kilo", "background-subagents"), ("opencode", "subtask")):
            assert shipped[aid].orchestration.keepalive == "session-goal"
            assert shipped[aid].orchestration.loop == loop


class TestHeartbeatHeldClaimIsNotInterrupted:
    """The invariant the keepalive exists to preserve: a lane whose claim is heartbeat-held
    is live (WORKING/STALE) -- never lapsed to STOPPED_* / INTERRUPTED -- and a plain resume
    offer refuses to re-interrupt it."""

    def test_a_heartbeat_held_lane_is_working(self):
        g = multi_lane()
        now = T0 + 800  # lane-work beat at T0+600: age 200 < ttl 1800 -> working
        st, cfg, plan = build_inputs(g.events, now)
        ledger = LN.build(g.events, st, cfg, now, plan)
        lane = next(ln for ln in ledger if ln.name == "lane-work")
        assert lane.state == S.WORKING
        assert lane.state not in S.UNFINISHED

    def test_a_heartbeat_held_lane_is_not_offered_for_resume(self):
        g = multi_lane()
        now = T0 + 800
        st, cfg, plan = build_inputs(g.events, now)
        ledger = LN.build(g.events, st, cfg, now, plan)
        entries = FL.registry(g.events, ledger, st, cfg, now)
        res = FL.resume(entries, "lane-work", st, now, cfg.lease.grace_s)
        assert res["eligible"] is False
        assert "live lease" in res["reason"]

    def test_a_lapsed_lane_is_the_only_interrupted_one(self):
        g = multi_lane()
        now = T0 + 1901  # lane-gone has had no beat in >> ttl: lapsed
        st, cfg, plan = build_inputs(g.events, now)
        ledger = LN.build(g.events, st, cfg, now, plan)
        gone = next(ln for ln in ledger if ln.name == "lane-gone")
        assert gone.state == S.STOPPED_UNKNOWN
        assert gone.state in S.UNFINISHED
