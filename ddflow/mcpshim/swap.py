"""Hot-swap of the shim's worker (SU-drain): start the new one, hand off, drain the old one.

Stdlib only, no clocks of its own: every wait is a bounded `Condition.wait` on the shim's lock,
with the bounds the shim already has (`hello_timeout_s` for the new worker, `drain_timeout_s`
for the old one).

    1. start the new worker and wait for its hello, checking its protocol major; a worker that
       does not come up, or speaks another major, is killed and the OLD worker keeps serving;
    2. under the shim's lock make the new worker current, so every request from now on goes to
       it (the calls already sent stay with the old worker, whose answers are still routed);
    3. send the old worker `drain` and wait, bounded, for it to finish what it runs and exit;
       one that does not is killed and the calls it still held get a typed `worker_lost`.

A request that was picked for the old worker just before step 2 and reaches it after its `drain`
is refused by it as `draining` and answered as a retryable `worker_error`. A worker asks for a
swap with a `METHOD` notification note (never forwarded to the client).
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from . import announce as AN
from . import proto as WP
from . import stale as ST
from .child import Worker
from .wire import log

if TYPE_CHECKING:
    from .shim import Shim

#: The notification method a worker sends (as a `note`) to ask the shim for a swap.
METHOD = "notifications/ddflow/swap"


def _no(code: str, message: str, kept_old: bool = True) -> dict[str, Any]:
    return {"ok": False, "swapped": False, "code": code, "message": message, "kept_old": kept_old}


def _pid(w: Worker | None) -> int | None:
    return w.proc.pid if w is not None else None


def start(shim: Shim, asker: Worker) -> None:
    """Swap in the background (the reader thread of the asking worker must not block). Only the
    current worker may ask: a draining or replaced one asking again would loop the swaps."""
    if shim.worker is not asker:
        log("swap: a request from a worker that is not the current one was ignored")
        return
    threading.Thread(target=hot_swap, args=(shim,), name="ddflow-shim-swap", daemon=True).start()


def hot_swap(
    shim: Shim, *, argv: list[str] | None = None, env: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Replace the shim's worker; a dict says what happened (`ok`, then the facts, or `code`)."""
    with shim.spawn_lock:
        if vars(shim).get("swapping"):
            return _no("swap_in_progress", "a swap is already running")
        vars(shim)["swapping"] = True
    try:
        return _swap(shim, argv or shim.argv, shim.env if env is None else env)
    finally:
        vars(shim)["swapping"] = False


def _swap(shim: Shim, argv: list[str], env: Mapping[str, str] | None) -> dict[str, Any]:
    with shim.spawn_lock:
        try:
            new = Worker(shim, argv, env)
        except OSError as exc:
            log(f"swap: could not start a worker ({type(exc).__name__})")
            return _no("new_worker_not_started", "the new worker could not be started")
        new.send(WP.hello())
        if not new.ready.wait(shim.lim["hello_timeout_s"]) or new.dead:
            new.kill()
            new.reap()
            log("swap: the new worker did not become ready; the old one stays")
            return _no("new_worker_not_ready", "the new worker did not say hello in time")
        if new.worker_proto != WP.PROTO_MAJOR:
            new.kill()
            new.reap()
            log("swap: the new worker speaks another protocol; the old one stays")
            return _no("incompatible_worker_proto", "the new worker speaks another protocol")
        with shim.lock:
            old = shim.worker
            shim.worker = new  # from here every new request goes to the new worker
            shim.argv, shim.env, shim.fatal = argv, env, None
    ST.record_worker(shim, new)
    log("swap: new worker is current")
    result: dict[str, Any] = {
        "ok": True,
        "swapped": True,
        "old_pid": _pid(old),
        "new_pid": _pid(new),
        "old_digest": getattr(old, "digest", "") if old else "",
        "new_digest": new.digest,
        "drained": True,
        "killed": False,
    }
    result["digest_changed"] = bool(old) and result["old_digest"] != new.digest
    if old is not None and not old.dead:
        if old.send(WP.drain()):
            with shim.cv:
                shim.cv.wait_for(lambda: old.dead, timeout=shim.lim["drain_timeout_s"])
        if not old.dead:
            old.kill()  # its reader then answers what it still held with `worker_lost`
            result["drained"], result["killed"] = False, True
            log("swap: the old worker did not drain in time and was killed")
        old.reap()
    AN.of(shim).on_swap(result)  # tell the client, if the interface changed
    return result
