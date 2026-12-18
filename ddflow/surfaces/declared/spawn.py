"""The `spawn` command, declared once: plan a worker agent (XA-spawn-plan) or start one (XA-spawn-run).

A plan starts and claims nothing; for a `{prompt_file}` worker it writes one private brief file
under `.ddflow/local/spawn/briefs/` (AA-spawn-plan-fixes). `--run` starts one supervised worker from
an approved template; `status`/`stop` read and stop it, `resume` re-invokes an ended lane's session.
The MCP form is the `spawn` action of the
existing `ddflow_admin` family (a wide family the lean profile does not list, so the lean tools list
does not grow; its 12 arguments would cost the `ddflow_view` family ~1 KB in both the lean and the
families listings, past the headroom those ratchets leave).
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
        native_tool=a.get("native_tool") or "",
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
        result=bool(a.get("result")),
        timeout_s=a.get("timeout"),
        cursor=a.get("seen") or "",
        blocking=bool(a.get("blocking")),
        agent=agent,
    )


def _text(out, a) -> str:
    """Both surfaces share the api's `text`."""
    return out.data.get("text", "")


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("spawn",),
        summary="plan a worker agent (--plan: starts nothing) or start one from an approved template, detached (--run); `status <lane>` reads it (--result: its fenced result), `wait [<lane>]` waits for it (no lane: for any lane of mine to need me), `stop <lane>` stops it, `resume <lane>` re-invokes its session",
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
            "Plan (plan=true) or start (run=true, template, item) a worker agent; verb=status|wait|stop|resume with "
            "lane reads, stops one (interrupt, then stop after lanes.stop_grace_s), or re-invokes an ended lane's session. A plan starts nothing: it returns route (run|native|process|manual), "
            "mode and instruct (the spawn_run call, or for process the agent_action envelope). A run starts one approved-template worker detached from "
            "the caller and returns lane, pid, log, worktree, holder at once; refused (exit 3) "
            "unless spawn.enabled, no kill file, template approved, caps and key names allow it."
        ),
        call=_call,
        payload=("plan", "text", "refused", "lane", "engine"),
        render=_text,
        params=(
            Param("plan", type="boolean", help="Plan a worker (starts nothing)."),
            Param(
                "run",
                type="boolean",
                help="Start a worker from template + item, detached.",
            ),
            Param(
                "verb",
                help="status: read a lane; wait: block until it ends; stop: stop it; resume: re-invoke an ended lane's session.",
                cli_help="`status <lane>`: read a lane started with --run (--result: its result); `wait <lane>`: block until it ends or --timeout, then its result; `stop <lane>`: interrupt it, then stop it after lanes.stop_grace_s; `resume <lane>` (--task T): re-invoke an ended lane's session",
                positional=True,
                nargs="?",
                choices=("status", "wait", "stop", "resume"),
                default=None,
            ),
            Param(
                "lane",
                help="Lane id a run returned (with status, wait, stop or resume).",
                cli_help="with status, wait, stop or resume: the lane id a run returned",
                positional=True,
                nargs="?",
                default=None,
            ),
            Param(
                "template",
                help="With run: the approved lane template.",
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
            Param(
                "native_tool",
                flag="--native-tool",
                help="Qualified native spawn tool exposed in the caller's session, if known.",
                default="",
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
            Param("result", type="boolean", help="With status: the worker's fenced result."),
            Param(
                "blocking",
                type="boolean",
                help="Engine call: start the lane, then wait for it (spawn.allow_blocking).",
            ),
            Param(
                "timeout",
                type="number",
                help="With wait: most seconds to block (capped by spawn.wait_timeout_s).",
            ),
            Param(
                "seen",
                help="With wait and no lane: the `seen` value the last call returned (reports each event once).",
                default="",
            ),
        ),
    ),
)
