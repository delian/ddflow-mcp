"""The automatic reap pass inside `ddflow cleanup --apply` (PC-reap-pass).

Runs only with `[procs].reap = auto`: the service (`services.procs.autoreap`) does the bounded,
ledger-only, identity-checked pass; this tells the caller what it did, in the output and in the
caller's inbox, so a stop nobody asked for in this call is never silent.

Ports and adapters: no new port. This is the surface layer: it picks the host adapters
(`proccontrol.DEFAULT`, `clock.DEFAULT`; a test passes the fakes) and delivers the message through
the inbox service; the decision and the reaping are in `services/procs/autoreap.py`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters import clock as CLK
from ..adapters import proccontrol as PC
from ..services import inbox as IB
from ..services.procs import autoreap as AR


def reap_pass(
    repo: Path,
    cfg: Any,
    log: Any,
    *,
    agent: str = "",
    table: PC.ProcControl | None = None,
    clock: CLK.Clock | None = None,
) -> list[str]:
    """The lines of what one pass did ([] when `reap` is not `auto` or there was nothing)."""
    told: list[str] = []
    undelivered: list[str] = []

    def tell(text: str) -> None:
        told.append(text)
        if agent:  # advisory: a full inbox never undoes a stop that already happened
            msg, why = IB.send(repo, agent, text, reason="message", sender="ddflow-reaper")
            if msg is None:  # a refusal (full inbox) is reported, never silent
                undelivered.append(f"the inbox message to {agent} was not delivered: {why}")

    res = AR.run_pass(
        log,
        cfg,
        PC.DEFAULT if table is None else table,
        CLK.DEFAULT if clock is None else clock,
        tell,
    )
    lines = res.text.splitlines() if res.outcomes else []
    return lines + undelivered if lines else lines
