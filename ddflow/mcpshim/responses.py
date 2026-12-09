"""Worker result translation and client-visible response commitment for the soft shim."""

from __future__ import annotations

from contextlib import suppress
from typing import Any

from .wire import fail, log


def forget_client_cancellation(shim: Any, cid: Any, rid: int) -> None:
    """Retire only THIS shim RID, never another generation sharing its client id."""
    with shim.cv:
        for states in (shim._cancelled_completed_clients, shim._awaiting_client_replies):
            try:
                rids = states.get(cid)
                if rids is not None:
                    rids.discard(rid)
                    if not rids:
                        states.pop(cid, None)
            except TypeError:
                pass  # malformed/unhashable request ids have no pending generation


def expect_client_response(shim: Any, cid: Any, rid: int) -> None:
    """Register this internal RID's short client-visible response interval."""
    with shim.cv:
        try:
            shim._awaiting_client_replies.setdefault(cid, set()).add(rid)
        except TypeError:
            pass


def deliver_response(shim: Any, worker: Any, frame: dict[str, Any]) -> None:
    """Translate one worker response, then commit it after cancellation revalidation."""
    kind = frame["t"]
    with shim.cv:
        entry = shim.pending.get(frame.get("id"))
        if entry is None or entry[3] is not worker:
            log(f"dropped a worker {kind} for an unknown request")
            return
        rid = frame["id"]
        del shim.pending[rid]
        shim._cancelled.discard(rid)
        shim.cv.notify_all()
        cid, has_id, method, _ = entry
        if kind == "error":
            reply = fail(
                cid,
                -32603,
                "ddflow's worker refused the call",
                "worker_error",
                worker_code=str(frame.get("code"))[:64],
                retry=True,
            )
        elif frame["msg"] is None:
            reply = fail(cid, -32603, "ddflow's worker gave no answer", "no_answer")
        else:
            reply = {**frame["msg"], "id": cid}
            result = reply.get("result")
            if method == "initialize" and isinstance(result, dict):
                shim.protocol = str(result.get("protocolVersion") or shim.protocol)
        if not has_id:
            forget_client_cancellation(shim, cid, rid)
            return
    commit_client_response(shim, cid, rid, reply, has_id)


def notification_allowed(shim: Any, frame: dict[str, Any], worker: Any) -> bool:
    """Lookup a worker note's ownership under CV; its caller owns the output lock."""
    with shim.cv:
        rid = frame["id"]
        return (
            rid not in shim._cancelled
            and shim.pending.get(rid, (None, True, None, worker if rid is None else None))[3]
            is worker
        )


def commit_client_response(
    shim: Any, cid: Any, rid: int, reply: dict[str, Any], has_id: bool
) -> None:
    """Commit under the request lock, then write without holding it across client I/O."""
    if not has_id:
        forget_client_cancellation(shim, cid, rid)
        return
    with shim.out_lock:
        with shim.cv:
            try:
                cancelled = rid in shim._cancelled_completed_clients.get(cid, set())
            except TypeError:
                cancelled = False  # tolerated malformed/unhashable ids have no cancellation map
            if cancelled:
                forget_client_cancellation(shim, cid, rid)
                return
            with suppress(TypeError):
                shim._committed_client_responses.add(rid)
        try:
            shim.write(reply)
        finally:
            with shim.cv:
                with suppress(TypeError):
                    shim._committed_client_responses.discard(rid)
                forget_client_cancellation(shim, cid, rid)
