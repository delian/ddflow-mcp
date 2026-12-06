"""The agent parity report: per agent and scenario step, the evidence and the run state (P-agent-parity.suite).

The scenario is one story every agent must be able to play through the launcher: claim, brief injected,
prompt captured, tool use monitored, gate recorded, compaction survived, stop, continue until the queue
is empty, quota pause and resume, resume after a crash, offboard. A cell has TWO independent parts:

* EVIDENCE: what is known about the agent for that step, derived from the descriptor facts and never
  guessed (``services.parity.answers``): ``VERIFIED`` (an overlay checked it live), ``DOCS`` (the
  descriptor declares it), ``NONE`` (a documented absence) or ``unverified`` (no recorded source).
  The weakest row the step rests on decides it.
* RUN: what the scenario run did for that step: ``fake-run`` (a scripted FAKE agent process played it
  through the launcher and the event log showed the outcome), ``failed`` (it ran and the log
  disagreed), or ``not-run`` (nothing played it). Never "passed": no real client is run by this
  suite, so a green cell proves ddflow's side of the contract against the agent's recorded stream
  shape, not the real client.

``score`` counts the steps an agent has evidence for (VERIFIED or DOCS): a number that only moves up
(the ratchet in tests/agent_parity/baseline.json). ``render`` writes the report; ``region`` wraps it
as a generated `agent-parity` README region (D-doc-regions).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from ..services import harnessreg as HR
from ..services.parity import answers as AN
from ..services.parity import catalog as CAT
from .readme_region import Region

REGION = "agent-parity"
VERIFIED, DOCS, NONE, UNVERIFIED = "VERIFIED", "DOCS", "NONE", "unverified"
FAKE_RUN, FAILED, NOT_RUN = "fake-run", "failed", "not-run"
RUN_STATES = (FAKE_RUN, FAILED, NOT_RUN)
#: strongest to weakest; a step is as strong as the weakest row it rests on.
_ORDER = (VERIFIED, DOCS, UNVERIFIED, NONE)
_FROM_FACT = {"verified": VERIFIED, "documented": DOCS, "unverified": UNVERIFIED, "none": NONE}
#: Evidence that counts towards the score.
KNOWN = frozenset({VERIFIED, DOCS})


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    rows: tuple[str, ...]  # catalog features (services/parity/catalog.toml) the step rests on


STEPS: tuple[Step, ...] = (
    Step("claim", "the lane claims its item in an isolated worktree", ("headless-launch", "state-dir-isolation")),
    Step("brief-injected", "the session-start brief reaches the agent", ("session-start-brief", "mcp-config")),
    Step("prompt-captured", "the prompt handed to the agent is captured", ("hook-injection-in-lanes", "headless-launch")),
    Step("tool-use-monitored", "tool use is seen and enforced", ("pre-tool-enforcement", "post-tool-recording", "stream-mapping")),
    Step("gate-recorded", "a gate outcome is recorded from inside the agent", ("post-tool-recording", "mcp-config")),
    Step("compaction-survived", "the brief survives a context compaction", ("session-start-brief", "instruction-file")),
    Step("stop", "an operator stop ends the lane", ("stop-on-lease-revocation", "stop-gate-reminder")),
    Step("continue-until-empty", "the lane continues until the queue is empty", ("stop-gate-reminder", "resume", "steer")),
    Step("quota-pause-resume", "a quota or budget stop pauses and resumes", ("limit-detection", "usage-and-cost", "resume")),
    Step("resume-after-crash", "a crashed lane resumes in its session", ("resume", "session-ingest")),
    Step("offboard", "the lane ends once and settles its cost", ("usage-and-cost", "stop-on-lease-revocation")),
)  # fmt: skip


def step_ids() -> tuple[str, ...]:
    return tuple(s.id for s in STEPS)


def unknown_rows(steps: Iterable[Step] = STEPS) -> list[str]:
    """Step rows that name no catalog feature (a typo would silently weaken a step)."""
    known = {r.feature for r in CAT.load().rows}
    return sorted({f for s in steps for f in s.rows if f not in known})


def grade(row_status: Mapping[str, str], step: Step) -> str:
    """The step's evidence: the weakest of its rows' evidence; a row with no status is unverified."""
    got = [row_status.get(f, UNVERIFIED) for f in step.rows]
    return max(got, key=_ORDER.index) if got else UNVERIFIED


def row_statuses(h: HR.Harness) -> dict[str, str]:
    """Evidence per catalog row. A row with no descriptor field has no recorded source: unverified."""
    out: dict[str, str] = {}
    for row in CAT.load().rows:
        out[row.feature] = _FROM_FACT[AN.answer(h, row)] if row.descriptor_fields else UNVERIFIED
    return out


def evidence(h: HR.Harness) -> dict[str, str]:
    statuses = row_statuses(h)
    return {s.id: grade(statuses, s) for s in STEPS}


def score(ev: Mapping[str, str]) -> int:
    return sum(1 for v in ev.values() if v in KNOWN)


def matrix(
    harnesses: Iterable[HR.Harness] | None = None,
    runs: Mapping[str, Mapping[str, str]] | None = None,
) -> list[dict]:
    """One row per agent: ``cells`` {step: {evidence, run}} and the ``score``.

    ``runs`` is ``{agent: {step: fake-run|failed}}``; every other cell is ``not-run`` (silence is
    never a run). A run state outside RUN_STATES is refused, so a result can not smuggle in "passed"."""
    runs = runs or {}
    if typos := unknown_rows():  # a step resting on a missing catalog row would silently weaken
        raise ValueError(f"scenario steps name no catalog row: {typos}")
    hs = list(HR.load() if harnesses is None else harnesses)
    for agent, got in runs.items():
        unknown = sorted(set(got) - set(step_ids()))
        if unknown:
            raise ValueError(f"{agent}: runs name no scenario step: {unknown}")
        bad = {v for v in got.values() if v not in RUN_STATES}
        if bad:
            raise ValueError(f"{agent}: run state {sorted(bad)} is not one of {RUN_STATES}")
    stray = sorted(set(runs) - {h.id for h in hs})
    if stray:
        raise ValueError(f"runs name no agent in this report: {stray}")
    out = []
    for h in hs:
        ev = evidence(h)
        got = runs.get(h.id, {})
        cells = {s: {"evidence": ev[s], "run": got.get(s, NOT_RUN)} for s in step_ids()}
        out.append({"agent": h.id, "cells": cells, "score": score(ev)})
    return sorted(out, key=lambda r: r["agent"])


def ran(rows: list[dict]) -> dict[str, int]:
    return {r["agent"]: sum(1 for c in r["cells"].values() if c["run"] == FAKE_RUN) for r in rows}


LEGEND = (
    "Cell = EVIDENCE / RUN. Evidence: VERIFIED (checked live by an overlay), DOCS (declared by the "
    "descriptor, not checked), NONE (documented absence), unverified (no recorded source). Run: "
    "fake-run (a scripted FAKE agent played the step through the launcher; the real client was NOT "
    "run), failed, not-run. No cell is passed against the real client: it was never run."
)


def render(rows: list[dict]) -> str:
    """The report as markdown: the legend, the matrix and, per agent, the number the ratchet pins."""
    ids = step_ids()
    lines = [
        LEGEND,
        "",
        "| agent | score | " + " | ".join(ids) + " |",
        "|" + "---|" * (len(ids) + 2),
    ]
    for r in rows:
        cells = " | ".join(f"{r['cells'][s]['evidence']} / {r['cells'][s]['run']}" for s in ids)
        lines.append(f"| {r['agent']} | {r['score']}/{len(ids)} | {cells} |")
    lines += ["", "Steps:"]
    lines += [f"- `{s.id}`: {s.title} (rows: {', '.join(s.rows)})" for s in STEPS]
    return "\n".join(lines)


def region(rows: list[dict]) -> str:
    """The generated README region around the report."""
    return Region(REGION, "agent parity report", lambda _t: render(rows)).block(render(rows))
