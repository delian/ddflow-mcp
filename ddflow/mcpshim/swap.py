"""Hot-swap of the shim's worker (SU-drain): start the new one, hand off, retire the old one.

Stdlib only, no clocks of its own: every wait is bounded, by `hello_timeout_s` for the new
worker and by the limits of `mcpshim.retire` for the old one.

    1. start the new worker and wait for its hello, checking its protocol major; a worker that
       does not come up, or speaks another major, is killed and the OLD worker keeps serving;
    2. under the shim's lock make the new worker current, so every request from now on goes to
       it (the calls already sent stay with the old worker, whose answers are still routed);
    3. retire the old worker (`mcpshim.retire`): it finishes the calls it runs, however many
       swaps happen meanwhile, and exits. Only steps 1 and 2 exclude another swap.

At most `retiring_max` old workers keep serving at a time; at that cap a busy worker is not
replaced (`too_many_retiring`) and stays current until one of them is gone.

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
from . import restart as RS
from . import retire as RT
from . import stale as ST
from .child import Worker
from .wire import log

if TYPE_CHECKING:
    from .shim import Shim

#: The notification method a worker sends (as a `note`) to ask the shim for a swap.
METHOD = "notifications/ddflow/swap"
#: The refusal code of a swap put off because `retiring_max` old workers still serve calls.
FULL = "too_many_retiring"


def _no(code: str, message: str, kept_old: bool = True) -> dict[str, Any]:
    return {"ok": False, "swapped": False, "code": code, "message": message, "kept_old": kept_old}


def _pid(w: Worker | None) -> int | None:
    return w.proc.pid if w is not None else None


def asked(shim: Shim, w: Worker, msg: dict[str, Any]) -> bool:
    """Whether a worker's note asks the shim for a swap or a hard restart (then it is under way)."""
    if "id" in msg or msg.get("method") not in (METHOD, RS.METHOD):
        return False
    if msg["method"] == METHOD:
        start(shim, w)
    else:
        shim.restart.request()
    return True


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
        old, result = _switch(shim, argv or shim.argv, shim.env if env is None else env)
        _untold(shim, +1)  # until the client heard of it, a hard restart would lose the news
    finally:
        vars(shim)["swapping"] = False  # the next swap need not wait for this one's old worker
    try:
        if not result["ok"]:
            return result
        if old is not None:
            state = RT.retire(shim, old)
            result.update({k: k == state for k in (RT.DRAINED, RT.KILLED, RT.RETIRING)})
        AN.of(shim).on_swap(result)  # tell the client, if the interface changed
        return result
    finally:
        _untold(shim, -1)


def _untold(shim: Shim, n: int) -> None:
    with shim.lock:
        vars(shim)["untold_swaps"] = vars(shim).get("untold_swaps", 0) + n


def _switch(
    shim: Shim, argv: list[str], env: Mapping[str, str] | None
) -> tuple[Worker | None, dict[str, Any]]:
    """Steps 1 and 2: the worker to retire (None: there is none) and what happened."""
    with shim.spawn_lock:
        if not RT.room(shim):
            log("swap: put off, too many old workers still serve calls")
            return None, _no(FULL, "too many old workers still serve calls")
        try:
            new = Worker(shim, argv, env)
        except OSError as exc:
            log(f"swap: could not start a worker ({type(exc).__name__})")
            return None, _no("new_worker_not_started", "the new worker could not be started")
        new.send(WP.hello())
        if not new.ready.wait(shim.lim["hello_timeout_s"]) or new.dead:
            new.kill()
            new.reap()
            log("swap: the new worker did not become ready; the old one stays")
            return None, _no("new_worker_not_ready", "the new worker did not say hello in time")
        if new.worker_proto != WP.PROTO_MAJOR:
            new.kill()
            new.reap()
            log("swap: the new worker speaks another protocol; the old one stays")
            return None, _no("incompatible_worker_proto", "the new worker speaks another protocol")
        with shim.lock:
            old = shim.worker
            shim.worker = new  # from here every new request goes to the new worker
            shim.argv, shim.env, shim.fatal = argv, env, None
            if old is not None:
                shim.retiring.append(old)
    ST.record_worker(shim, new)
    RS.new_worker(shim, new, swapped=old is not None)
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
        "retiring": False,
    }
    result["digest_changed"] = bool(old) and result["old_digest"] != new.digest
    return old, result
