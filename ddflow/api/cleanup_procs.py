"""The automatic reap pass inside `ddflow cleanup --apply` (PC-reap-pass).

Runs only with `[procs].reap = auto`: the service (`services.procs.autoreap`) does the bounded,
ledger-only, identity-checked pass; this tells the caller what it did, in the output and in the
caller's inbox, so a stop nobody asked for in this call is never silent.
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

    def tell(text: str) -> None:
        told.append(text)
        if agent:  # advisory: a full inbox never undoes a stop that already happened
            IB.send(repo, agent, text, reason="message", sender="ddflow-reaper")

    res = AR.run_pass(log, cfg, table or PC.DEFAULT, clock or CLK.DEFAULT, tell)
    return res.text.splitlines() if res.outcomes else []
