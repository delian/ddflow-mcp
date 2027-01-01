"""Which store keeps the commands that ddflow refused (`adapters.refusal_store`): asked in this one
place, by those who note a refusal (`api.refusal_notes`) and by the closing report
(`services.report_closing`).

Ports and adapters: the port `RefusalStore` with its default adapter, a file of this machine. Whatever
goes into the event log (the kept final report) names only how many there are."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..adapters.refusal_store import (
    DRAFTED,
    FAILED,
    REFUSED,
    LocalRefusals,
    Refusal,
    RefusalStore,
)
from ..core.clock import now_iso
from .redact_report import redactor

__all__ = [
    "DRAFTED", "FAILED", "REFUSED", "Refusal", "RefusalStore", "keep", "reason_in", "store",
]  # fmt: skip

#: The most characters of a command and of a reason that are kept.
CHARS = 400
#: Set only after the runner's event-log write succeeds.
RUNNER_RECORDED = "Guard recorded: "
#: How a line begins that ddflow prints beside the reason of a refusal, never as one.
_ASIDE = re.compile(r"\s*(?:(?:NOTE|RECALL|ddflow: warning):|ddflow: waiting for the events lock)")


def store(repo: Path) -> RefusalStore:
    """The store of ``repo``: the one line to change for another place."""
    return LocalRefusals(repo)


def reason_in(said: str) -> str:
    """What is said without the lines ddflow prints beside a reason, "" when that was all."""
    return " ".join(" ".join(x for x in said.splitlines() if not _ASIDE.match(x)).split())


def keep(
    repo: Path, cfg: Any, agent: str, command: str, reason: str, outcome: str = REFUSED
) -> None:
    """Keep that ``agent`` was refused ``command`` in the project ``repo``, both redacted and cut.
    For the commands of ddflow (`api.refusal_notes`) and for a lane's guard (`swarm.lanehooks_check`)."""
    if not (Path(repo) / ".ddflow").is_dir():
        return
    clean = redactor("log", cfg)
    said = clean.text(reason).text
    line = " ".join(clean.text(command).text.split())[:CHARS]
    why = (reason_in(said) or " ".join(said.split()))[:CHARS]
    store(repo).add(Refusal(now_iso(), agent, line, why, outcome))
