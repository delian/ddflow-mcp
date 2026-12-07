"""`review triage --batch`: many verdicts in one process (bug B-review-triage-slow-per-finding).

Split from `triaging.py`, which sits at the 30k file-size ratchet."""

from __future__ import annotations

import unicodedata
from pathlib import Path
from typing import Any

from ...core import outcome as O
from .._base import load_scope
from ..review_finding_ref import MIN_PREFIX, normalize
from .triaging import triage

#: The default bound on one call (one serial `triage` per entry); `limit=` / `--batch-limit` changes it.
MAX_BATCH = 100


def _batch_entry_problem(n: int, e: Any) -> str:
    """Why batch entry ``n`` is not {finding, verdict, probe[, replace]}, or ""."""
    if not isinstance(e, dict):
        return f"entry {n} is not an object with finding, verdict and probe"
    finding = e.get("finding")
    if isinstance(finding, str):
        finding = normalize(finding)
    if (
        isinstance(finding, bool)
        or not isinstance(finding, (int, str))
        or finding in ("", 0)
        or (
            isinstance(finding, str)
            and finding.isdecimal()
            and finding.isdigit()
            and (len(finding) < MIN_PREFIX or not finding.isascii())
            and all(unicodedata.decimal(char) == 0 for char in finding)
        )
    ):
        return f"entry {n} names no finding (a number or a digest prefix)"
    if e.get("verdict") not in ("refuted", "confirmed"):
        return f"entry {n} ({e['finding']}) has no verdict: refuted or confirmed"
    if not isinstance(e.get("probe"), str) or not e["probe"].strip():
        return f"entry {n} ({e['finding']}) has no probe"
    if not isinstance(e.get("replace", False), bool):
        return f"entry {n} ({e['finding']}) has a replace that is not true or false"
    return ""


def triage_batch(
    repo: Path,
    item: str,
    *,
    gate: str = "",
    entries: list[dict[str, Any]] | None = None,
    limit: int = MAX_BATCH,
    agent: str = "",
) -> O.Outcome:
    """Record many triage verdicts in ONE call (bug B-review-triage-slow-per-finding).

    A CLI call loads and folds the whole event log, so N calls pay for it N times; here one
    process makes N verdicts, each through `triage` (so every refusal, settlement and mirror
    rule is the single-verdict one). A malformed batch is refused before anything is recorded;
    a verdict `triage` refuses is named on its own line, the others stay recorded, and the call
    fails when any was refused -- never a silent drop.

    Ports and adapters: no new port. This service-layer function reuses `triage` (the api
    service over the event-log store port, `_load`/`EventLog`); the surface command
    `review triage --batch` is the only adapter and does the file read, JSON decode and printing.
    The batch runs in `load_scope(follow=True)`: the first `triage` folds the log and every event
    appended after it is applied to that held State (`core.model.extend`), so the reload `triage`
    does after its append is not another fold (bug B2cd3eb0396). The State is derived; the log
    stays the only record, and a log that another writer moved is folded afresh."""
    rows = list(entries or [])
    if limit < 1:
        why = f"--batch-limit must be at least 1, not {limit}"
        return O.failed("review.triage", why, id=item, gate=gate, text=why)
    if len(rows) > limit:
        why = (
            f"{len(rows)} entries is over the batch cap of {limit}: split the file "
            f"or raise it with --batch-limit"
        )
        return O.failed("review.triage", why, id=item, gate=gate, text=why)
    if not rows:
        return O.failed("review.triage", "the batch holds no entries", id=item, text="empty batch")
    for n, e in enumerate(rows, 1):
        if why := _batch_entry_problem(n, e):
            return O.failed("review.triage", why, id=item, gate=gate, text=why)
    lines: list[str] = []
    refused = 0
    with load_scope(follow=True):  # one fold for the whole batch (bug B2cd3eb0396)
        outs = [_one(repo, item, gate, e, agent) for e in rows]
    for n, (e, out) in enumerate(zip(rows, outs, strict=True), 1):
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


def _one(repo: Path, item: str, gate: str, e: dict[str, Any], agent: str) -> O.Outcome:
    return triage(
        repo,
        item,
        gate=gate,
        finding=e["finding"],
        verdict=e["verdict"],
        probe=e["probe"],
        replace=e.get("replace", False),
        agent=agent,
    )
