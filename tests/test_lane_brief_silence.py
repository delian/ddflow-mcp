"""B88c7829b39: a headless lane ran ``ddflow ci run`` in the foreground and was stopped for silence,
three times. The opencode-family lane instructions (kilo gets them too) now name the silence bound and
the detached-job route."""

from __future__ import annotations

from pathlib import Path

from ddflow.services.lanes import opencode as OC


def test_a_lane_is_told_the_silence_bound_and_the_job_route():
    text = OC.instructions("lane-1", "T1", Path("/w"))
    said = next(p for p in text.split("\n") if "[lanes].run_idle_s" in p)
    assert "is stopped" in said and "foreground" in said
    assert "ddflow wait --job" in said


def test_the_lane_instructions_give_the_job_route_under_the_lanes_identity():
    text = OC.instructions("lane-1", "T1", Path("/w"))
    assert "ddflow job run <item> '<command>' --agent lane-1" in text
    assert "do not end your turn while it runs" in text
    # a bare `ddflow wait` waits on the queue, not on the job
    assert "ddflow wait --job <job id> --timeout <seconds> --agent lane-1" in text
    # not the approval wait's number: it can exceed the silence bound
    assert "at most half the bound (`ddflow config lanes.run_idle_s` prints it" in text
