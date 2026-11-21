"""`ddflow approvals why ID` (RA-why): who or what approved a request, with the evidence.

Read-only and open to any identity: it explains a request, it answers nothing."""

from __future__ import annotations

from pathlib import Path

from ..core import outcome as O
from ..services.approvals import why as WH
from ._base import _load


def approvals_why(repo: Path, ask_id: str, *, agent: str = "") -> O.Outcome:
    _log, cfg, st = _load(repo, agent)
    why = WH.explain(st, cfg, ask_id)
    if why is None:
        return O.failed("approvals.why", f"no ask {ask_id}")
    auto = " (automatic)" if why["automatic"] else ""
    lines = [f"{ask_id}: {why['class']}{auto}: {why['summary']}"]
    lines += [f"  {k}: {v}" for k, v in why["evidence"].items() if v != ""]
    if why["claimed_level"] and why["level"] != why["claimed_level"]:
        lines.append(f"  level: verified L{why['level']}, answer claims L{why['claimed_level']}")
    if why["anomaly"]:
        lines.append(f"  ANOMALY: {why['anomaly']}")
    return O.ok("approvals.why", why=why, text="\n".join(lines))
