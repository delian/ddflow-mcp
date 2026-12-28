"""What the shim checks before it answers: that the snapshot is servable and the worker current.

Stdlib only (plus the package version). `servable` picks the interface snapshot a connection may
be answered from (SU-init-fast); `freshen` swaps a worker whose source changed since it started
(B183a60f80a), or says it could not, before a request runs on old code.
"""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Any

from . import snapshot as S
from . import stale as ST
from . import swap as SW
from .limits import clamp
from .wire import WORKER_UNAVAILABLE, fail, log

if TYPE_CHECKING:
    from .shim import Shim


def servable(shim: Shim, want: Any) -> dict[str, Any] | None:
    """The snapshot this connection may be answered from, or None (ask a worker)."""
    data = S.read(shim.repo)
    if data is None or not S.fresh(data, shim.version):
        return None
    name = shim.client_info.get("name", "")
    if not name or data.get("client") != name:
        return None  # the tier (and so the tool list) was chosen for another client
    age_cap = {**shim.lim, **clamp(data.get("limits"))}["init_max_age_s"]
    written = data.get("written_at")
    if isinstance(written, bool) or not isinstance(written, (int, float)):
        return None
    if age_cap <= 0 or not 0 <= time.time() - written <= age_cap:
        return None
    # `tools` were built for the newest protocol: a connection on an older one asks a worker.
    ok = S.initialize_result(data, want)["protocolVersion"] == data["protocols"][0]
    return data if ok else None


def freshen(shim: Shim) -> dict[str, Any] | None:
    """Before a forwarded request: swap a worker whose source changed since it started. None when the
    worker is current (or was just replaced); a `worker_stale` error when the source changed and
    no worker on it could be brought up (the request is then NOT run on old code). One exception:
    with `retiring_max` old workers still serving calls, a busy worker stays current and serves
    this request too, until one of them is gone (ending a running call loses work). The look is
    bounded: at most every `stale_check_every_s`, and the swap by the shim's hello timeout."""
    now = time.monotonic()
    looked = now - shim.src_checked < shim.lim["stale_check_every_s"]
    if not shim.lim["stale_swap"]:
        if not looked:  # the shim's own code is another matter: `shim_hard_restart` decides
            shim.src_checked = now
            ST.note_own(shim)
        return None
    if looked:
        cached = shim.stale_refusal  # (refusal, the worker it was about): void once that is gone
        return cached[0] if cached and shim.worker is cached[1] else None
    shim.src_checked, shim.stale_refusal = now, None
    old = shim.worker
    if old is None or old.dead or not (files := old.src.changed()):
        shim.restart.look()
        return None
    ST.note_own(shim)
    log(f"the worker's source changed ({len(files)} file(s)): swapping")
    done, out = threading.Event(), {}
    end = time.monotonic() + shim.lim["hello_timeout_s"] * 2 + 5

    def run() -> None:
        while True:  # another swap may still be starting its new worker: wait for it, bounded
            out.clear()
            out.update(SW.hot_swap(shim))
            if out.get("code") != "swap_in_progress" or time.monotonic() > end:
                return done.set()
            done.wait(0.05)

    threading.Thread(target=run, name="ddflow-shim-stale-swap", daemon=True).start()
    while not done.is_set() and shim.worker is old and time.monotonic() < end:
        done.wait(0.02)  # the switch, not the drain of the old worker, ends the wait
    if shim.worker is not old and shim.worker is not None:
        return None
    why = out.get("code", "swap_pending")
    if done.is_set() and why == SW.FULL:
        return None
    if not done.is_set() or why == "swap_in_progress":
        shim.src_checked = float("-inf")  # another swap is still running: look again, no cache
    log(f"the stale worker could not be replaced ({why}): the call is refused")
    refusal = fail(
        None,
        WORKER_UNAVAILABLE,
        f"ddflow's source changed on disk ({ST.describe(files)}) and a worker on the new code "
        f"could not be started ({why}): the call was not run. Fix the code, then retry; or "
        "reconnect the MCP server",
        "worker_stale",
        retry=True,
        changed=len(files),
    )
    if shim.src_checked != float("-inf"):
        shim.stale_refusal = (refusal, old)
    return refusal
