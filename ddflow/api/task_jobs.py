"""The durable half of the MCP tasks (XA-mcp-tasks): a task is a detached job, so its state,
result, cap and stop are read and done here, through the services; `surfaces/mcp_tasks.py` keeps
the wire (what a client declared, the `CreateTaskResult`, which operations answer a task).
"""

from __future__ import annotations

import json
import os
import signal
import time
from pathlib import Path
from typing import Any

from ..core import clock
from ..services import jobs as J
from ..services.approvals import view as V
from ..services.redact_report import redact_secrets
from . import jobs as JA
from ._base import _load_fresh

#: Appended to a task's command: how `get`, `cancel` and the cap tell a task's job.
MARK = "ddflow-mcp-task"
#: In a worker task's command only: it is run by the offload worker, its answer is in the log.
WORKER_MARK = "_worker_main"
#: The `job.ended` note `cancel` records.
CANCEL_NOTE = "cancelled by tasks/cancel"
#: The id the worker's one answer frame carries in the task's log.
FRAME_ID = "task"
#: Bounds on what a result carries (r-bounded-everything): the log tail read, the text kept.
LOG_TAIL_BYTES = 1 << 20
RESULT_MAX_CHARS = 100_000
#: How long `cancel` waits for the stopped process to be gone.
CANCEL_WAIT_S = 3.0


def _state(repo: Path, agent: str):
    return _load_fresh(repo, agent)


def launch_task(repo: Path, item: str, command: str, *, agent: str = "", cwd: str = "") -> str:
    """Start `command` as a detached job marked as a task; the job id is the task id."""
    out = JA.job_detach(repo, item, f"{command}\n# {MARK}", cwd=cwd or str(repo), agent=agent)
    if out.exit != 0 or not out.data.get("id"):
        raise RuntimeError(out.reason or "the task could not be started")
    return str(out.data["id"])


def _running_tasks(st: Any) -> int:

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
    try:
        return any(
            r.get("requested_by") == job.by and f":{job.item}:" in str(r.get("subject", ""))
            for r in V.waiting_for_a_person(st)
        )
    except (KeyError, TypeError, AttributeError):
        return False


def _frame(log_path: str) -> dict[str, Any] | None:
    """The worker's answer frame in a task's log (its last line that is one), or None."""
    try:
        with Path(log_path).open("rb") as fh:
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
        message, _n = redact_secrets(str(err.get("message", "")), cfg)
        code_ = err.get("code")
        return "failed", {
            "error": {
                "code": code_ if isinstance(code_, int) else -32603,
                "message": message[:RESULT_MAX_CHARS],
            }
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
