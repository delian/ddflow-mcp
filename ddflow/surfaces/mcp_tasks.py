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
import os
import shlex
import signal
import sys
import time
from pathlib import Path
from typing import Any

from ..adapters.fsio import file_lock
from ..config import Config
from ..core import clock
from . import mcp_protocol as protocol
from .tools import family_schema as _FAMILIES

EXT = "io.modelcontextprotocol/tasks"
#: The protocol revisions at which the extension is specified stable.
REVISIONS = ("2026-07-28",)
#: Appended to a worker task's command: how `tasks/get` and the cap tell a task's job.
MARK = "ddflow-mcp-task"
#: In a worker task's command only: it is run by the offload worker, its answer is in the log.
WORKER_MARK = "_worker_main"
#: The `job.ended` note `tasks/cancel` records.
CANCEL_NOTE = "cancelled by tasks/cancel"
#: The id the worker's one answer frame carries in the task's log.
FRAME_ID = "task"
#: Bounds on what a result carries (r-bounded-everything): the log tail read, the text kept.
LOG_TAIL_BYTES = 1 << 20
RESULT_MAX_CHARS = 100_000
#: How long `tasks/cancel` waits for the stopped process to be gone.
CANCEL_WAIT_S = 3.0

#: Operation (tool member name) -> how a call becomes a task: `worker` (run the call in a
#: detached worker) or `job` (the call itself starts the job). Adding an operation is one
#: `register` line, which is how `lanes launch` joins once it exists.
OPS: dict[str, str] = {}


def register(tool: str, mode: str = "worker") -> None:
    """Make `tool` (a tool member name) a long operation that may answer a task."""
    if mode not in ("worker", "job"):
        raise ValueError(f"task mode {mode!r}: worker or job")
    OPS[tool] = mode


register("ddflow_gate_run")
register("ddflow_review")
register("ddflow_job_run", "job")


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
    except Exception:
        return False


def mode_of(srv: Any, msg: dict[str, Any]) -> str:
    """The task mode of a `tools/call` (`worker`, `job`), or "" when it answers a plain result."""
    params = msg.get("params")
    if msg.get("method") != "tools/call" or not isinstance(params, dict) or not declared(msg):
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


def _state(repo: Path, agent: str):
    from ..api._base import _load_fresh

    return _load_fresh(repo, agent)


def launch_task(repo: Path, item: str, command: str, *, agent: str = "", cwd: str = "") -> str:
    """Start `command` as a detached job marked as a task; the job id is the task id."""
    from ..api import jobs as JA

    out = JA.job_detach(repo, item, f"{command}\n# {MARK}", cwd=cwd or str(repo), agent=agent)
    if out.exit != 0 or not out.data.get("id"):
        raise RuntimeError(out.reason or "the task could not be started")
    return str(out.data["id"])


def _running_tasks(st: Any) -> int:
    from ..services import jobs as J

    return sum(
        1
        for j in st.jobs.values()
        if MARK in j.command and not j.ended_at and J.status(j).state == "running"
    )


def over_cap(repo: Path, agent: str) -> str:
    """The refusal text when `[mcp].task_max` tasks already run, else ""."""
    _log, cfg, st = _state(repo, agent)
    cap = cfg.mcp.task_max
    if _running_tasks(st) >= cap:
        return (
            f"{cap} task(s) are already running (at most [mcp].task_max = {cap}). Poll one to "
            "its end with tasks/get, or call again when one has finished."
        )
    return ""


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


def create_worker(srv: Any, msg: dict[str, Any], agent: str) -> dict[str, Any]:
    """`CreateTaskResult` for a worker operation, or a plain tool error naming the cap."""
    from .mcp._reply import _text

    mid = msg.get("id")
    local = srv.repo / ".ddflow" / "local" / "tasks"
    local.mkdir(parents=True, exist_ok=True)
    # The cap check and the launch are one step across every server process of the project.
    with file_lock(local / ".cap.lock", 10.0):
        if why := over_cap(srv.repo, agent):
            return protocol.ok(mid, _text(why, error=True, meta={"exit": 2}))
        return _launch_worker(srv, msg, agent, local)


def _launch_worker(srv: Any, msg: dict[str, Any], agent: str, local: Path) -> dict[str, Any]:
    from .mcp._reply import _text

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
    fd = os.open(job_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # the call's arguments
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(job, fh)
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
        return protocol.ok(mid, _text(f"could not start the task: {exc}", error=True))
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

_NOW = clock.now_iso


def _task_fields(cfg: Any, job: Any, status: str, message: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {
        "taskId": job.id,
        "status": status,
        "createdAt": job.started_at,
        "lastUpdatedAt": job.ended_at or _NOW(),
        "ttlMs": cfg.mcp.task_ttl_s * 1000,
        "pollIntervalMs": cfg.mcp.task_poll_ms,
    }
    if message:
        out["statusMessage"] = message
    return out


def create_result(repo: Path, jid: str, agent: str) -> dict[str, Any]:
    _log, cfg, st = _state(repo, agent)
    job = st.jobs[jid]
    return {"resultType": "task", **_task_fields(cfg, job, "working", "started")}


def _pending_ask(st: Any, job: Any) -> bool:
    """Does an operator approval wait that THIS task's agent asked for, about THIS task's item
    (an ask's subject names `cmd:<verb>:<item>:<target>`)? A task with no item never does."""
    if not job.by or not job.item:
        return False
    from ..services.approvals import view as V

    try:
        return any(
            r.get("requested_by") == job.by and f":{job.item}:" in str(r.get("subject", ""))
            for r in V.waiting_for_a_person(st)
        )
    except Exception:
        return False


def _frame(log_path: str) -> dict[str, Any] | None:
    """The worker's answer frame in a task's log (its last line that is one), or None."""
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - LOG_TAIL_BYTES))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        if not line.startswith("{"):
            continue
        try:
            frame = json.loads(line)
        except ValueError:
            continue
        if isinstance(frame, dict) and frame.get("id") == FRAME_ID and "method" not in frame:
            return frame
    return None


def redacted_result(result: dict[str, Any], cfg: Any) -> dict[str, Any]:
    """A call result for a task: serverInfo `_meta` and `resultType` dropped, every text block
    secret-masked and bounded."""
    from ..services.redact_report import redact_secrets

    out = {k: v for k, v in result.items() if k not in ("resultType", "_meta")}
    blocks = []
    for block in out.get("content") or []:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            text, _n = redact_secrets(block["text"], cfg)
            if len(text) > RESULT_MAX_CHARS:
                text = text[:RESULT_MAX_CHARS] + "\n[truncated: the run's record has the rest]"
            block = {**block, "text": text}  # noqa: PLW2901
        blocks.append(block)
    if "content" in out:
        out["content"] = blocks
    return out


def _worker_outcome(cfg: Any, job: Any, code: int | None) -> tuple[str, dict[str, Any]]:
    frame = _frame(job.log)
    if frame is None:
        why = "the task's worker ended without an answer"
        if code not in (None, 0):
            why += f" (exit {code})"
        return "failed", {"error": {"code": -32603, "message": why}}
    if isinstance(frame.get("error"), dict):
        err = frame["error"]
        return "failed", {
            "error": {"code": int(err.get("code", -32603)), "message": str(err.get("message", ""))}
        }
    res = frame.get("result")
    return "completed", {"result": redacted_result(res if isinstance(res, dict) else {}, cfg)}


def _plain_outcome(cfg: Any, job: Any, code: int | None) -> tuple[str, dict[str, Any]]:
    """A job that is not a worker task (`ddflow_job_run`): its exit and where its log is."""
    if code == 0:
        text = f"job {job.id} exited 0; its output is in {job.log}"
        return "completed", {"result": {"content": [{"type": "text", "text": text}]}}
    return "failed", {"error": {"code": -32603, "message": f"job {job.id} ended with exit {code}"}}


def _task_job(st: Any, task_id: Any) -> Any:
    """The job a task id names: only a job that was started AS a task (its command carries
    `MARK`); any other job id, a job some agent started by hand, is no task."""
    job = st.jobs.get(task_id) if isinstance(task_id, str) else None
    if job is None or MARK not in job.command:
        raise ValueError(f"unknown task {task_id!r}")
    return job


def mark_args(mode: str, args: dict[str, Any]) -> dict[str, Any]:
    """The arguments of a `job` operation, its command marked so the job is a task."""
    cmd = args.get("command")
    if mode != "job" or not isinstance(cmd, str) or not cmd.strip():
        return args
    return {**args, "command": f"{cmd}\n# {MARK}"}


def get(repo: Path, task_id: str, agent: str) -> dict[str, Any]:
    """The `tasks/get` result; ValueError (invalid params) for an id that is no live task."""
    from ..services import jobs as J

    _log, cfg, st = _state(repo, agent)
    job = _task_job(st, task_id)
    if clock.age_s(job.started_at) > cfg.mcp.task_ttl_s:
        raise ValueError(f"task {task_id!r} expired (ttl {cfg.mcp.task_ttl_s} s)")
    s = J.status(job)
    base = lambda status, msg="": _task_fields(cfg, job, status, msg)  # noqa: E731
    if job.ended_at and job.note.startswith(CANCEL_NOTE):
        return {"resultType": "complete", **base("cancelled", "cancelled")}
    if s.state in ("running", "elsewhere"):
        if _pending_ask(st, job):
            ask = {
                "method": "elicitation/create",
                "params": {
                    "mode": "form",
                    "message": "An operator approval is pending for this task. Answer it in "
                    "the operator's chat, then poll again.",
                    "requestedSchema": {"type": "object", "properties": {}},
                },
            }
            return {
                "resultType": "complete",
                **base("input_required", "waiting for an operator approval"),
                "inputRequests": {"operator": ask},
            }
        return {"resultType": "complete", **base("working", s.detail)}
    code = s.exit_code
    worker = WORKER_MARK in job.command
    status, body = (_worker_outcome if worker else _plain_outcome)(cfg, job, code)
    if status == "failed" and not worker and code is None:
        body = {"error": {"code": -32603, "message": f"job {job.id} was stopped ({s.detail})"}}
    return {"resultType": "complete", **base(status, s.detail), **body}


def update(repo: Path, task_id: str, agent: str) -> dict[str, Any]:
    """`tasks/update`: acknowledged, nothing applied. The only ask a task raises is an operator
    approval, which a person answers through the approvals channel, never through a tool
    result; responses are ignored, as the spec allows for a key nothing waits on."""
    get(repo, task_id, agent)  # unknown id: invalid params
    return {"resultType": "complete"}


def cancel(repo: Path, task_id: str, agent: str) -> dict[str, Any]:
    """`tasks/cancel`: stop the job's process (its whole session) and record that it was
    cancelled. Cooperative: a process that outlives the wait stays `working` until it ends."""
    from ..api import jobs as JA
    from ..services import jobs as J

    _log, _cfg, st = _state(repo, agent)
    job = _task_job(st, task_id)
    if job.ended_at or J.status(job).state != "running":
        return {"resultType": "complete"}
    if job.proc_start and J.proc_start(job.pid) != job.proc_start:
        return {"resultType": "complete"}  # the pid is another process now: never signal it
    try:
        os.killpg(job.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(job.pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + CANCEL_WAIT_S
    while time.monotonic() < deadline and J.alive(job.pid):
        time.sleep(0.05)
    if not J.alive(job.pid):  # still running past the wait: it stays `working` until it ends
        JA.job_end(repo, task_id, note=CANCEL_NOTE, agent=agent)
    return {"resultType": "complete"}
