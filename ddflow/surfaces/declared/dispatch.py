"""The `dispatch` command, declared once: the dispatcher's plan (DX-dispatch-plan) and, with
`launch`, dispatch mode launch (P-agent-parity.dispatch-launch).

`surfaces/parsers/` registers the command line half and `surfaces/tools/__init__.py`
takes the MCP entry. Read-only by construction unless `--tick` records the plan as one
audit note; it starts nothing unless `launch` runs under dispatch.mode=launch (D-no-daemon-r2).
"""

from __future__ import annotations

from ..registry import Command, Param, by_tool


def _call(repo, a, agent):
    """Import the read half lazily, inside the call (the api reaches jinja2)."""
    from ...api.dispatch import dispatch

    if a.get("switch"):
        from ...api.dispatch_launch import switch

        return switch(repo, a["switch"], agent=agent)
    if a.get("launch"):
        from ...api.dispatch_launch import launch

        return launch(
            repo,
            backend=a.get("backend") or "",
            phase=a.get("phase") or "",
            item=a.get("item") or "",
            agent=agent,
        )
    return dispatch(
        repo,
        mode="tick" if a.get("tick") else "plan",
        phase=a.get("phase") or "",
        item=a.get("item") or "",
        agent=agent,
    )


def _text(out, a) -> str:
    """Both surfaces share the api's `text`."""
    return out.data["text"]


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("dispatch",),
        summary="the dispatcher's plan: what to start now, in order, on which lane (advise only)",
        tool="ddflow_dispatch",
        family="ddflow_view",
        action="dispatch",
        wire_shape=(["dispatch"], {}),
        tier="all",
        help_group="Doing the work",
        description=(
            "Compute which queue items to start right now from the free slots, the ready "
            "set, conflicts and pin waits: the ordered items (bug fixes first, then "
            "priority), each with the lane to run it, its globs and why; and the lanes to "
            "RESUME, YIELD or NUDGE. Its bounded actions recover, resume, complete or fill "
            "work with an owner, deadline, attempt budget and exact CLI/MCP call. Advise only, "
            "idempotent. tick=true also records one audit note. Advise only without launch: it never starts or claims an agent. launch=true (operator-set dispatch.mode=launch, dispatch.enabled, no kill file) starts at most dispatch.launch_max planned lanes through the named lane backend, only from templates a person approved at their current digest; switch=off|on|status is the kill switch."
        ),
        call=_call,
        payload=(
            "mode",
            "free",
            "limit",
            "starts",
            "moves",
            "actions",
            "actions_total",
            "actions_omitted",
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
                "tick",
                type="boolean",
                help="Record the plan as one audit note (advise + audit).",
                cli_help="record one audit note (advise + audit)",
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
