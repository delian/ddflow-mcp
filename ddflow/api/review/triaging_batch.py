"""`review triage --batch`: many verdicts in one process (bug B-review-triage-slow-per-finding).

Split from `triaging.py`, which sits at the 30k file-size ratchet."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...core import outcome as O
from .triaging import triage


def _batch_entry_problem(n: int, e: Any) -> str:
    """Why batch entry ``n`` is not {finding, verdict, probe[, replace]}, or ""."""
    if not isinstance(e, dict):
        return f"entry {n} is not an object with finding, verdict and probe"
    if e.get("finding") in (None, "", 0):
        return f"entry {n} names no finding (a number or a digest prefix)"
    if e.get("verdict") not in ("refuted", "confirmed"):
        return f"entry {n} ({e['finding']}) has no verdict: refuted or confirmed"
    if not isinstance(e.get("probe"), str) or not e["probe"].strip():
        return f"entry {n} ({e['finding']}) has no probe"
    return ""


def triage_batch(
    repo: Path,
    item: str,
    *,
    gate: str = "",
    entries: list[dict[str, Any]] | None = None,
    agent: str = "",
) -> O.Outcome:
    """Record many triage verdicts in ONE call (bug B-review-triage-slow-per-finding).

    A CLI call loads and folds the whole event log, so N calls pay for it N times; here one
    process makes N verdicts, each through `triage` (so every refusal, settlement and mirror
    rule is the single-verdict one). A malformed batch is refused before anything is recorded;
    a verdict `triage` refuses is named on its own line, the others stay recorded, and the call
    fails when any was refused -- never a silent drop."""
    rows = list(entries or [])
    if not rows:
        return O.failed("review.triage", "the batch holds no entries", id=item, text="empty batch")
    for n, e in enumerate(rows, 1):
        if why := _batch_entry_problem(n, e):
            return O.failed("review.triage", why, id=item, gate=gate, text=why)
    lines: list[str] = []
    refused = 0
    for n, e in enumerate(rows, 1):
        out = triage(
            repo,
            item,
            gate=gate,
            finding=e["finding"],
            verdict=e["verdict"],
            probe=e["probe"],
            replace=bool(e.get("replace", False)),
            agent=agent,
        )
        said = out.data.get("text") or out.reason
        if out.exit == 0:
            lines.append(f"[{n}] {said}")
        else:
            refused += 1
            lines.append(f"[{n}] REFUSED {e['finding']}: {said}")
    text = "\n".join(lines) + f"\n{len(rows) - refused} recorded, {refused} refused"
    if refused:
        return O.failed(
            "review.triage", text, id=item, gate=gate, text=text, recorded=len(rows) - refused
        )
    return O.ok("review.triage", id=item, gate=gate, text=text, recorded=len(rows))
