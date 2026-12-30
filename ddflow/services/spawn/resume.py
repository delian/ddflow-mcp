"""``ddflow spawn resume <lane>``: what may be resumed, judged before anything starts. Pure.

A spawned lane that ended can be re-invoked in the agent session its stream reported, through the
descriptor's ``[headless].resume_flag``, under the same lane identity, worktree and lease, by the
same supervisor as ``spawn --run`` (P-agent-parity.launcher, rescoped 2026-11-26). The facts (the
registry entry, the lane's ``lane.ended`` record, the harness's resume flag, the cap) come from the
caller (``api.spawn_run.resume``); the run's own refusals (kill file, ``spawn.enabled``, template
approval at its digest, caps, key NAME, endpoint slots) are judged there by ``services.spawn.run``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .run import Refusal

#: What a resumed session is told when the caller gives no ``--task``.
DEFAULT_TASK = (
    "Continue where you stopped and finish the item. ddflow writes the report: before you end, file "
    "what its records do not hold."
)


def refusals(
    lane: str,
    entry: Any,
    ended: Mapping[str, Any] | None,
    *,
    live: bool,
    resume_flag: str,
    max_resumes: int,
    worktree_exists: bool,
    home_kept: bool = True,
    harness_now: str = "",
    live_note: str = "",
) -> list[Refusal]:
    """Why ``lane`` may not be resumed now, each with the exact next call; empty means it may."""
    out: list[Refusal] = []
    if live:
        out.append(
            Refusal(
                "live",
                f"lane {lane} is still {entry.state}"
                + (f" ({live_note})" if live_note else "")
                + ": only an ended lane is resumed",
                f"ddflow spawn wait {lane}, or ddflow spawn stop {lane}",
            )
        )
        return out
    if entry.state not in ("ended", "failed"):
        out.append(
            Refusal(
                "unsettled",
                f"lane {lane} is {entry.state} but its supervisor is not live: its last run is "
                "unsettled, so an older end record cannot admit another agent",
                f"ddflow spawn status {lane}; if the agent pid it names still runs, a person ends "
                f"that process (ddflow signals only its own supervisor); then ddflow spawn stop "
                f"{lane} settles the run and ddflow spawn resume {lane} continues it",
            )
        )
        return out
    session = str((ended or {}).get("session") or "")
    if not session:
        out.append(
            Refusal(
                "no_session",
                f"lane {lane} has no session id: its stream reported none (the harness's stream "
                "rules map no session) or it never started",
                f"ddflow spawn --run --template {entry.template} --item {entry.item}  (a fresh run)",
            )
        )
    if not resume_flag:
        out.append(
            Refusal(
                "no_resume_flag",
                "the harness's descriptor names no [headless].resume_flag: its sessions cannot be "
                "resumed headless",
                f"ddflow spawn --run --template {entry.template} --item {entry.item}  (a fresh run)",
            )
        )
    if not home_kept:
        out.append(
            Refusal(
                "no_agent_home",
                "the harness keeps its sessions in its private agent home, which is removed when "
                "the lane ends (AA-resume-agent-home)",
                f"ddflow spawn --run --template {entry.template} --item {entry.item}  (a fresh run)",
            )
        )
    if entry.resumes >= max_resumes:
        out.append(
            Refusal(
                "max_resumes",
                f"lane {lane} was resumed {entry.resumes} time(s); spawn.max_resumes is "
                f"{max_resumes}",
                "ddflow config spawn.max_resumes <n>, or a fresh run with spawn --run",
            )
        )
    started_on = str(getattr(entry, "harness", "") or "")
    if harness_now and started_on != harness_now:
        was = (
            f"ran on {started_on}"
            if started_on
            else "has no recorded harness (it predates the record)"
        )
        out.append(
            Refusal(
                "harness_changed",
                f"lane {lane} {was} but its template now names {harness_now}: a session id "
                "belongs to the harness that made it",
                f"ddflow spawn --run --template {entry.template} --item {entry.item}  (a fresh run)",
            )
        )
    if not worktree_exists:
        out.append(
            Refusal(
                "no_worktree",
                f"the lane's worktree {entry.worktree} is gone (merged or removed): a resume runs "
                "in the same tree",
                f"ddflow spawn --run --template {entry.template} --item {entry.item}",
            )
        )
    return out


def session_of(ended: Mapping[str, Any] | None) -> str:
    """The session id the lane's end record names ("" = none)."""
    return str((ended or {}).get("session") or "")


def prompt(item: str, task: str) -> str:
    """What the resumed session is sent: the caller's task, else the default continuation."""
    return f"[{item}] {task.strip() or DEFAULT_TASK}"
