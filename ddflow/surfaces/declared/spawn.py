"""The `spawn` command, declared once: a plan for starting a worker agent (XA-spawn-plan).

Read-only by construction: it starts nothing and claims nothing. The MCP form is the `spawn` action of
the existing `ddflow_admin` family (a wide family the lean profile does not list, so the lean tools list
does not grow; its 12 arguments would cost the `ddflow_view` family ~1 KB in both the lean and the families
listings, past the headroom those ratchets leave). The verb that runs a worker is XA-spawn-run.
"""

from __future__ import annotations

import importlib

from ..registry import Command, Param


def _call(repo, a, agent):
    """Import the api lazily, inside the call (it reaches the briefing templates)."""
    return importlib.import_module("ddflow.api.spawn").spawn(
        repo,
        plan=bool(a.get("plan")),
        run=bool(a.get("run")),
        verb=a.get("verb") or "",
        lane=a.get("lane") or "",
        template=a.get("template") or "",
        worker=a.get("worker") or "",
        master=a.get("master") or "auto",
        model=a.get("model") or "",
        route=a.get("route") or "",
        effort=a.get("effort") or "",
        permissions=a.get("permissions") or "",
        budget_usd=a.get("budget_usd"),
        item=a.get("item") or "",
        worktree=a.get("worktree") or "new",
        task=a.get("task") or "",
        remote=bool(a.get("remote")),
        depth=int(a.get("depth") or 0),
        agent=agent,
    )


def _text(out, a) -> str:
    """Both surfaces share the api's `text`."""
    return out.data.get("text", "")


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("spawn",),
        summary="plan a worker agent (--plan: starts nothing) or start one from an approved template, detached (--run); `status <lane>` reads it",
        tool="ddflow_spawn",
        family="ddflow_admin",
        action="spawn",
        wire_shape=(
            ["spawn", "--plan", "--worker", "w", "--model", "m", "--master", "person"],
            {"plan": True, "worker": "w", "model": "m", "master": "person"},
        ),
        tier="all",
        help_group="Doing the work",
        description=(
            "Start (run=true, with template and item) one worker from a lane template a person "
            "approved, detached from the caller: returns lane, pid, log, worktree and holder at "
            "once; verb=status with lane reads a started lane. Refuses unless spawn.enabled, no "
            "kill file, template approved, caps and key names allow it (exit 3). "
            "Plan (plan=true) a worker agent for a caller; starts nothing. Returns route "
            "(native|process|manual), mode (spawn: ddflow could run it here; instruct: the "
            "caller is an agent or ddflow is remote) and, to run, the agent_action envelope: "
            "argv, cwd, expected outcome and the ddflow_session note call that records the "
            "result as agent_reported. Refusals name the next call; unknown facts are listed "
            "unverified. Exit 3: refused."
        ),
        call=_call,
        payload=(
            "plan",
            "text",
            "refused",
            "lane",
            "pid",
            "log",
            "worktree",
            "holder",
            "item",
            "template",
            "job",
            "poll",
            "state",
            "events",
            "supervisor_alive",
            "lane_pid",
            "supervisor_pid",
            "master",
            "depth",
            "budget_usd",
            "route",
            "started_at",
            "ended_at",
            "detail",
        ),
        render=_text,
        params=(
            Param("plan", type="boolean", help="Plan a worker (starts nothing)."),
            Param(
                "run",
                type="boolean",
                help="Start one worker from an approved lane template (template, item), detached from the caller.",
            ),
            Param(
                "verb",
                help="status: read a started lane (with lane).",
                cli_help="`status <lane>`: read a lane started with --run",
                positional=True,
                nargs="?",
                choices=("status",),
                default=None,
            ),
            Param(
                "lane",
                help="With status: the lane id a run returned.",
                cli_help="with status: the lane id a run returned",
                positional=True,
                nargs="?",
                default=None,
            ),
            Param(
                "template",
                help="With run: the approved lane template (swarm.launch_templates_file).",
                default="",
            ),
            Param(
                "worker",
                help="Worker harness id (ddflow harness list).",
                cli_help="the worker's harness id (ddflow harness list)",
            ),
            Param(
                "master",
                help="Caller: a harness id, person, or auto (default).",
                cli_help="the caller's harness id, `person`, or `auto` (the default: read from the environment)",
                default="auto",
            ),
            Param("model", help="Worker model id.", default=""),
            Param("route", help="Model-catalog route (provider endpoint).", default=""),
            Param("effort", help="Effort level the worker harness supports.", default=""),
            Param(
                "permissions",
                help="The worker harness's permissions profile.",
                default="",
            ),
            Param(
                "budget_usd",
                type="number",
                help="Spend cap in USD.",
                flag="--budget-usd",
            ),
            Param("item", help="Item the worker takes.", default=""),
            Param(
                "worktree",
                help="new (default), adopt the item's, or none.",
                choices=("new", "adopt", "none"),
                default="new",
            ),
            Param("task", help="Task text for the brief.", default=""),
            Param(
                "remote",
                type="boolean",
                help="ddflow cannot touch the caller's shell: only instruct.",
            ),
            Param("depth", type="integer", help="Caller's spawn depth (0 = top).", default=0),
        ),
    ),
)
