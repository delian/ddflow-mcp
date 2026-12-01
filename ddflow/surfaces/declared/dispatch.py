"""The `dispatch` command, declared once: the dispatcher's plan (DX-dispatch-plan).

`surfaces/parsers/` registers the command line half and `surfaces/tools/__init__.py`
takes the MCP entry. Plan is read-only; tick writes a fingerprint-collapsed audit and
pause/resume records a drain flag. It starts nothing (D-sched-no-daemon).
"""

from __future__ import annotations

from ..registry import Command, Param, by_tool


def _call(repo, a, agent):
    """Import the read half lazily, inside the call (the api reaches jinja2)."""
    from ...api.dispatch import dispatch
    from ...core.outcome import refused

    if a.get("pause") and a.get("resume"):
        reason = "Choose either pause or resume for one dispatch call."
        return refused("dispatch", reason, text=reason)
    return dispatch(
        repo,
        mode="tick" if a.get("tick") else "plan",
        phase=a.get("phase") or "",
        item=a.get("item") or "",
        agent=agent,
        since=a.get("since") or "",
        pause=True if a.get("pause") else (False if a.get("resume") else None),
    )


def _text(out, a) -> str:
    """Both surfaces share the api's `text`."""
    return out.data["text"]


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("dispatch",),
        summary="bounded dispatch@2 actions with exact calls, stable fingerprints and peer-safe refill",
        tool="ddflow_dispatch",
        family="ddflow_view",
        action="dispatch",
        wire_shape=(["dispatch"], {}),
        tier="all",
        help_group="Doing the work",
        description=(
            "Return the bounded, actor-neutral dispatch@2 action stream: recover, complete, "
            "resume, verify, approve-relay, refill, park, wait and stop, each with a stable id, "
            "mode, lane, item, evidence and exact CLI/MCP call. The control session performs "
            "refill/resume; no daemon or native session-resume primitive is assumed. Reuse a "
            "fingerprint with since to suppress unchanged actions. tick records at most one "
            "dispatch.acted event per fingerprint; pause records a drain flag. Hard stop: "
            ".ddflow/local/dispatch.stop. Never starts or claims an agent itself."
        ),
        call=_call,
        payload=(
            "mode",
            "state",
            "fingerprint",
            "tick_id",
            "unchanged",
            "actor",
            "caps",
            "next_in_s",
            "next_check_s",
            "free",
            "limit",
            "starts",
            "moves",
            "actions",
            "actions_total",
            "actions_omitted",
            "peers",
            "chains",
            "text",
        ),
        render=_text,
        params=(
            Param(
                "plan",
                type="boolean",
                help="Derive the read-only action stream (explicit alias for the default).",
                cli_help="derive the read-only action stream (the default)",
            ),
            Param(
                "tick",
                type="boolean",
                help="Record at most one dispatch.acted audit for this fingerprint.",
                cli_help="record at most one dispatch.acted audit for this fingerprint",
            ),
            Param(
                "since",
                help="A prior fingerprint: return unchanged=true and no repeated actions.",
                cli_help="a prior fingerprint: suppress repeated actions when unchanged",
            ),
            Param(
                "pause",
                type="boolean",
                help="Record the drain flag: no new recover, resume or refill actions.",
                cli_help="record the drain flag (running work finishes; no new starts)",
            ),
            Param(
                "resume",
                type="boolean",
                help="Clear the recorded drain flag without resuming a native session.",
                cli_help="clear the drain flag (no native session resumption is assumed)",
            ),
            Param(
                "phase",
                help="Restrict the ready set to this phase (optional).",
                cli_help="restrict the ready set to this phase",
            ),
            Param(
                "item",
                help="Restrict monitor actions to this exact item or phase id (optional).",
                cli_help="restrict monitor actions to this item or phase",
            ),
        ),
    ),
)

BY_TOOL = by_tool(COMMANDS)
