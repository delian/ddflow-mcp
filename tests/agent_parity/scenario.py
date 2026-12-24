"""The behavioural scenario, played against a FAKE agent through the launcher (P-agent-parity.suite).

Each ``step_*`` plays one scenario step for one worker over ``spawn --run`` / ``status`` / ``stop`` /
``resume`` and asserts on the EVENT LOG and the registry (never model text). It returns a
``(state, note)``: ``fake-run`` when the step was played and the log agreed, ``not-run`` (with the
reason) when the fake cannot play it for this agent; an assertion failure is ``failed``. The fake is the
agent's recorded stream shape, so ``fake-run`` is never proof against the real client.
Steps nothing here can play yet (gate-recorded, compaction-survived, continue-until-empty) are not
listed: the report shows them ``not-run``.
"""

from __future__ import annotations

import json
import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fixtures" / "fake_agents"))
import fake_agent as FA
from _wait import scaled, wait_until

from ddflow.services import jobs as J
from ddflow.services.lanes import registry as REG
from ddflow.views import parity as P

ITEM = "X-1"
MASTER = "claude-lead"
SETTLED = ("ended", "failed", "gone")
QUOTA_WAIT_S = 10.0  # a ceiling for a stop that never comes (scaled twice: 160 s on a quiet host)
Outcome = tuple[str, str]


def _door(seen: dict) -> dict:
    return {**seen["home_files"], **seen["hermes_home_files"], **seen["files"]}


def _prompt(seen: dict) -> str:
    """What the agent was handed as its task: stdin, or the prompt file its argv names."""
    if seen["stdin"].strip():
        return seen["stdin"]
    return "\n".join(t for t in seen["files"].values() if ITEM in t)


def _run(proj, worker: str, mode: str = "ok", settle=SETTLED, s: float = 60):
    FA.set_mode(proj.rec, worker, mode)
    proj.templates((worker, worker))
    lane = proj.start(worker, MASTER)
    return lane, proj.wait_state(lane, *settle, s=s)


def play(proj, worker: str, step: str) -> Outcome:
    """Play one step; the proj fixture is fresh per call."""
    try:
        return _STEPS[step](proj, worker)
    except AssertionError as e:
        return P.FAILED, str(e)[:300]


def step_claim(proj, worker):
    lane, st = _run(proj, worker)
    assert st["state"] == "ended", st
    seen = FA.record(proj.rec, worker)
    assert seen["cwd"] == st["worktree"] and ITEM in st["worktree"], seen["cwd"]
    assert Path(st["worktree"]).resolve() != proj.repo.resolve()
    assert REG.read(proj.repo, lane).master == MASTER
    return P.FAKE_RUN, ""


def step_brief_injected(proj, worker):
    lane, _st = _run(proj, worker)
    seen = FA.record(proj.rec, worker)
    door = _door(seen)
    assert any("mcp" in t.lower() and lane in t for t in door.values()), list(door)
    assert seen["env"]["DDFLOW_AGENT"] == lane
    return P.FAKE_RUN, ""


def step_prompt_captured(proj, worker):
    _lane, _st = _run(proj, worker)
    text = _prompt(FA.record(proj.rec, worker))
    assert ITEM in text, text[:200]
    return P.FAKE_RUN, ""


def step_tool_use(proj, worker):
    _lane, st = _run(proj, worker)
    names = [e["event"] for e in st["events"]]
    if "tool" not in names:
        return P.NOT_RUN, "the recorded stream shape carries no tool event"
    assert names[0] == "started", names
    return P.FAKE_RUN, ""


def step_stop(proj, worker):
    cfg = proj.repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text() + "\n[lanes]\nstop_grace_s = 1\n")
    FA.set_mode(proj.rec, worker, "ignore-int")
    proj.templates((worker, worker))
    lane = proj.start(worker, MASTER)
    proj.wait_state(lane, "running", s=30)
    wait_until(lambda: proj.status(lane).get("lane_pid"), scaled(30))
    pid = proj.status(lane)["lane_pid"]
    code, _got, raw = proj.spawn("stop", lane)
    assert code == 0, raw
    proj.wait_state(lane, "ended")
    assert not J.alive(pid)
    assert [e["class"] for e in proj.ended(lane)] == ["operator_stopped"], proj.ended(lane)
    return P.FAKE_RUN, ""


def _tokens_only(st: dict) -> bool:
    """The stream reported a token count and no USD with it, so no budget stop can come: the stream's
    own answer, where the time that has passed only measures the host (Bae094e6ff3). Prose settles
    too (kilo, opencode) and says nothing about usage: an event without tokens is not an answer."""
    usage = [e for e in st.get("events", []) if "tokens" in e["fields"]]
    return bool(usage) and not any("cost" in e["fields"] for e in usage)


def step_quota(proj, worker):
    FA.set_mode(proj.rec, worker, "budget")
    proj.templates((worker, worker))
    lane = proj.start(worker, MASTER)
    last: dict = {}

    def answered() -> bool:
        last.update(proj.status(lane))
        return last.get("state") in SETTLED or _tokens_only(last)

    wait_until(answered, scaled(QUOTA_WAIT_S), what="the budget stop")
    if last["state"] not in SETTLED:
        proj.spawn("stop", lane)
        return P.NOT_RUN, "the stream reports tokens only, no USD: no budget stop to play"
    classes = [e["class"] for e in proj.ended(lane)]
    assert classes == ["budget_stopped"], classes
    FA.set_mode(proj.rec, worker, "ok")  # BEFORE resume: the resumed fake reads its mode at start
    code, _got, raw = proj.spawn("resume", lane)
    if code != 0:
        # a descriptor that names no resume flag cannot resume headless: documented, not a failure
        assert "no_resume_flag" in raw, f"resume refused unexpectedly: {raw[:200]}"
        return P.NOT_RUN, "budget stop played; the descriptor names no resume flag"
    st = proj.wait_state(lane, *SETTLED, s=60)
    assert st["state"] == "ended" and st["resumes"] >= 1, st
    return P.FAKE_RUN, ""


def step_resume_after_crash(proj, worker):
    FA.set_mode(proj.rec, worker, "hang")
    proj.templates((worker, worker))
    lane = proj.start(worker, MASTER)
    proj.wait_state(lane, "running", s=30)
    wait_until(lambda: proj.status(lane).get("lane_pid"), scaled(30))
    ent = REG.read(proj.repo, lane)
    for pid in (ent.supervisor_pid, proj.status(lane)["lane_pid"]):
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    st = proj.wait_state(lane, "gone", s=30)  # the crash is SEEN: no supervisor, no end record
    assert proj.ended(lane) == [], proj.ended(lane)
    code, _got, raw = proj.spawn("resume", lane)
    assert code == 3 and "ddflow spawn status" in raw, raw  # refused with the exact next call
    assert st["state"] == "gone"
    # no ddflow route settles an orphaned attempt yet (filed as a bug), so the resume half is not played
    return (
        P.NOT_RUN,
        "crash detected and resume refused with its next call; the orphan cannot be settled to resume",
    )


def step_offboard(proj, worker):
    lane, st = _run(proj, worker)
    assert st["state"] == "ended", st
    assert len(proj.ended(lane)) == 1, proj.ended(lane)
    names = {e["event"] for e in st["events"]}
    assert "settled" in names, names  # the cost is settled, not dropped
    assert FA.final(worker) in json.dumps(proj.spawn("status", lane, "--result")[1])
    return P.FAKE_RUN, ""


_STEPS = {
    "claim": step_claim,
    "brief-injected": step_brief_injected,
    "prompt-captured": step_prompt_captured,
    "tool-use-monitored": step_tool_use,
    "stop": step_stop,
    "quota-pause-resume": step_quota,
    "resume-after-crash": step_resume_after_crash,
    "offboard": step_offboard,
}
PLAYED = tuple(_STEPS)
