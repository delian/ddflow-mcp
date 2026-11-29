"""MCP Tasks (`io.modelcontextprotocol/tasks`, stable at protocol revision 2026-07-28) for the
long operations (XA-mcp-tasks).

A client that declared the extension in the `_meta` of a `tools/call` gets, for a registered
long operation, a `CreateTaskResult` at once instead of a call that blocks until the run ends;
it polls `tasks/get`, may answer `tasks/update` and stops the run with `tasks/cancel`.

The task id IS the id of a detached ddflow job (`api.jobs`, the `job.started` / `job.ended`
events), so it is durable by construction: it survives a client reconnect and a server restart
and no new event kind exists. A *worker* operation (`ddflow_gate_run`, `ddflow_review`) runs
as the same worker process the stdio server already offloads to (`mcp._offload._worker_main`),
launched as a detached job whose log receives the one JSON-RPC answer frame; `tasks/get` reads
that frame back as the task's result. A *job* operation (`ddflow_job_run`) already is a job: its
reply is turned into a task over the job it started.

Spec: https://modelcontextprotocol.io/specification/draft/basic/utilities/tasks and the
extension repository https://github.com/modelcontextprotocol/ext-tasks (schema 2026-07-28, status
Stable, read 2026-11-16: `Task`, `CreateTaskResult`, `tasks/get|update|cancel`).

Nothing here is returned to a client that did not declare the extension on THAT request, on a
connection at a revision in `REVISIONS`, with `[mcp].tasks = auto`.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any

from ..adapters import mcp as MCP
from ..adapters.fsio import atomic_write, file_lock
from ..api.task_jobs import (  # noqa: F401  (the durable half, re-exported for callers and tests)
    FRAME_ID,
    MARK,
    cancel,
    create_result,
    get,
    launch_task,
    mark_args,
    over_cap,
    redacted_result,
    update,
)
from ..config import Config
from ..core import clock
from . import mcp_protocol as protocol
from .tools import family_schema as _FAMILIES

EXT = "io.modelcontextprotocol/tasks"
#: The protocol revisions at which the extension is specified stable.
REVISIONS = ("2026-07-28",)
#: Operation (tool member name) -> how a call becomes a task: `worker` (run the call in a
#: detached worker) or `job` (the call itself starts the job). Adding an operation is one
#: `add_op` line, which is how `lanes launch` joins once it exists.
OPS: dict[str, str] = {}
#: Internal fallback marker: task capacity is saturated, so the MCP handler must run
#: the operation through its normal blocking/typed path instead.
FALLBACK = "__ddflow_task_fallback__"


def add_op(tool: str, mode: str = "worker") -> None:
    """Make `tool` (a tool member name) a long operation that may answer a task."""
    if mode not in ("worker", "job"):
        raise ValueError(f"task mode {mode!r}: worker or job")
    OPS[tool] = mode


add_op("ddflow_gate_run")
add_op("ddflow_review")
add_op("ddflow_job_run", "job")


def _meta(msg: dict[str, Any]) -> dict[str, Any]:
    params = msg.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta if isinstance(meta, dict) else {}


def declared(msg: dict[str, Any]) -> bool:
    """Did THIS request declare the extension on a revision that specifies it? The client
    capabilities are read by `mcp_protocol.client_of`, the read the handshake already uses."""
    if _meta(msg).get(protocol.META_VERSION) not in REVISIONS:
        return False
    exts = protocol.client_of(msg)[1].get("extensions")
    return isinstance(exts, dict) and isinstance(exts.get(EXT), dict)


def enabled(repo: Path) -> bool:
    try:
        return Config.load(repo).mcp.tasks == "auto"
    except (OSError, ValueError):
        return False


def mode_of(srv: Any, msg: dict[str, Any]) -> str:
    """The task mode of a `tools/call` (`worker`, `job`), or "" when it answers a plain result."""
    params = msg.get("params")
    if msg.get("method") != MCP.TOOLS_CALL or not isinstance(params, dict) or not declared(msg):
        return ""
    if not isinstance(params.get("name"), str) or getattr(srv, "_no_task", False):
        return ""
    member = _FAMILIES.member_of(params["name"], params.get("arguments"))
    return OPS.get(member, "") if enabled(srv.repo) else ""


def wants_worker_task(srv: Any, msg: dict[str, Any]) -> bool:
    """Would this call be answered as a worker task (so the server must not offload it)?"""
    return mode_of(srv, msg) == "worker"


def advertise(repo: Path, discovered: dict[str, Any]) -> dict[str, Any]:
    """`server/discover` capabilities with the extension, when tasks are on."""
    if enabled(repo):
        caps = discovered.setdefault("capabilities", {})
        caps.setdefault("extensions", {})[EXT] = {}
    return discovered


# -- the durable side: jobs ---------------------------------------------------------------


def _worker_command(repo: Path, job_file: Path) -> str:
    root = str(Path(__file__).resolve().parents[2])
    code = "from ddflow.surfaces.mcp import _worker_main as m; m()"
    return (
        f"PYTHONPATH={shlex.quote(root)} {shlex.quote(sys.executable)} -c {shlex.quote(code)} "
        f"< {shlex.quote(str(job_file))}"
    )


def _without_task_ext(msg: dict[str, Any], call_id: str) -> dict[str, Any]:
    """The call as the worker runs it: id fixed, the extension withdrawn (it answers the plain
    result, which the task then carries), its progress token dropped (no client listens)."""
    out = json.loads(json.dumps(msg))
    out["id"] = call_id
    meta = out["params"]["_meta"]
    caps = meta.get(protocol.META_CLIENT_CAPS)
    if isinstance(caps, dict) and isinstance(caps.get("extensions"), dict):
        caps["extensions"].pop(EXT, None)
    meta.pop("progressToken", None)
    return out


def _error(text: str, exit_code: int) -> dict[str, Any]:
    """A tool error result: the text, `isError`, and the exit code the package speaks."""
    return {
        "content": [{"type": "text", "text": text}],
        "isError": True,
        "_meta": {"exit": exit_code},
    }


def create_worker(srv: Any, msg: dict[str, Any], agent: str) -> dict[str, Any]:
    """`CreateTaskResult` for a worker operation, or a blocking fallback at task capacity."""
    mid = msg.get("id")
    local = srv.repo / ".ddflow" / "local" / "tasks"
    local.mkdir(parents=True, exist_ok=True)
    # The cap check and the launch are one step across every server process of the project.
    with file_lock(local / ".cap.lock", 10.0):
        if why := over_cap(srv.repo, agent):
            return {FALLBACK: True, "reason": why}
        return _launch_worker(srv, msg, agent, local)


def _launch_worker(srv: Any, msg: dict[str, Any], agent: str, local: Path) -> dict[str, Any]:
    mid = msg.get("id")
    job_file = local / f"{clock.run_stamp()}.json"
    job = {
        "repo": str(srv.repo),
        "called_from": str(srv.called_from),
        "agent": agent,
        "msg": _without_task_ext(msg, FRAME_ID),
        "protocol": srv.protocol,
        "state_key": protocol.state_key().hex(),
    }
    # the call's arguments: private to this user, and never over a file that is already there
    atomic_write(job_file, json.dumps(job), mode=0o600, exclusive=True)
    args = (msg.get("params") or {}).get("arguments") or {}
    item = args.get("id") if isinstance(args.get("id"), str) else ""
    try:
        jid = launch_task(
            srv.repo,
            item or "",
            _worker_command(srv.repo, job_file),
            agent=agent,
        )
    except RuntimeError as exc:
        return protocol.ok(mid, _error(f"could not start the task: {exc}", 1))
    return protocol.ok(mid, create_result(srv.repo, jid, agent))


def job_reply(srv: Any, reply: dict[str, Any], agent: str) -> dict[str, Any]:
    """A `ddflow_job_run` reply as a task over the job it started; the plain reply when it
    started none (a refusal, a bad call) or its job id cannot be read."""
    res = reply.get("result") if isinstance(reply, dict) else None
    if not isinstance(res, dict) or res.get("isError"):
        return reply
    for block in res.get("content") or []:
        try:
            body = json.loads(block.get("text", ""))
        except (ValueError, TypeError, AttributeError):
            continue
        jid = body.get("id") if isinstance(body, dict) else None
        if isinstance(jid, str) and jid:
            return protocol.ok(reply.get("id"), create_result(srv.repo, jid, agent))
    return reply


# -- the wire shapes ----------------------------------------------------------------------
