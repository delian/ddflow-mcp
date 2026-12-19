"""The `dispatch` command, declared once: the dispatcher's plan (DX-dispatch-plan) and, with
`launch`, dispatch mode launch (P-agent-parity.dispatch-launch).

`surfaces/parsers/` registers the command line half and `surfaces/tools/__init__.py`
takes the MCP entry. Plan is read-only; tick writes a fingerprint-collapsed audit and
pause/resume records a drain flag. It starts nothing unless `launch` runs under
dispatch.mode=launch (D-sched-no-daemon, D-no-daemon-r2).
"""

from __future__ import annotations

from ...core.outcome import refused
from ..registry import Command, Param, by_tool


def _call(repo, a, agent):
    """Import the api half lazily, inside the call (the api reaches jinja2)."""
    from ...api.dispatch_launch import route

    if a.get("pause") and a.get("resume"):
        reason = "Choose either pause or resume for one dispatch call."
        return refused("dispatch", reason, text=reason)
    return route(
        repo,
        state=a.get("switch") or "",
        launch_it=bool(a.get("launch")),
        backend=a.get("backend") or "",
        tick=bool(a.get("tick")),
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
            "mode, lane, item, evidence and exact CLI/MCP call. The ordered starts also retain "
            "the free-slot plan, priority, lane, globs and legacy RESUME, YIELD or NUDGE moves. "
            "Reuse a fingerprint with since to suppress unchanged actions. tick records at most "
            "one dispatch.acted event per fingerprint; pause records a drain flag. The action "
            "stream's hard stop is .ddflow/local/dispatch.stop. Without launch it never starts "
            "or claims an agent. launch=true (operator-set dispatch.mode=launch, "
            "dispatch.enabled, no kill file) starts at most dispatch.launch_max planned lanes "
            "through the named lane backend, only from templates a person approved at their "
            "current digest; switch=off|on|status is the launch kill switch."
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
            "backend",
            "started",
            "skipped",
            "held",
            "launching",
            "enabled",
            "kill_file",
            "kill_file_present",
            "refused",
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
                "launch",
                type="boolean",
                help="Launch mode: START the planned lanes through the lane backend (dispatch.mode=launch, operator-set, approved templates only, kill switch, caps).",
                cli_help="start the planned lanes through the lane backend (needs dispatch.mode=launch)",
            ),
            Param(
                "backend",
                help="With launch: the lane backend to start through (default dispatch.backend), any name in the backend registry.",
                cli_help="with --launch: the lane backend (default dispatch.backend)",
            ),
            Param(
                "switch",
                help="The launch kill switch: off (stop launching at once), on, or status.",
                cli_help="launch kill switch: `ddflow dispatch off|on|status`",
                choices=("on", "off", "status"),
                positional=True,
                nargs="?",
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
