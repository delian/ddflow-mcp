"""Chunks a reviewer could not review: what a round charges, and the retry on another reviewer
(B-review-rounds-wasted-on-truncated-output).

A reviewer that spends its tokens reasoning (TRUNCATED), is out of quota or is killed leaves
chunks "NOT reviewed". Such a round must not use up the review budget, and the lost chunks get
ONE more try on another reviewer of the gate before the round ends."""

from __future__ import annotations

import re
from typing import Any

from .engine import chunk_files
from .model import PARTIAL, REVIEWED, ReviewResult


def uncharged(evidence: dict[str, Any], min_share: float) -> dict[str, Any] | None:
    """The marker a PARTIAL round carries when it reviewed less than ``min_share`` of its
    chunks (``[review].partial_min_share``; <= 0 = never), else None: it charges no round.
    A record with no coverage on it is charged, as before."""
    total = evidence.get("chunks_total")
    reviewed = evidence.get("reviewed")
    if (
        min_share <= 0
        or evidence.get("status") != "PARTIAL"
        or not isinstance(total, int)
        or total < 1
        or not isinstance(reviewed, list)
    ):
        return None
    share = len(reviewed) / total
    if share >= min_share:
        return None
    return {
        "share": round(share, 3),
        "min_share": min_share,
        "why": f"{len(reviewed)}/{total} chunk(s) reviewed: below [review].partial_min_share, "
        "so the round is recorded but charges no round of [review].max_rounds",
    }


def files_diff(diff: str, files: list[str]) -> str:
    """``diff`` cut to the whole sections of ``files``."""
    want = set(files)
    parts = [p for p in re.split(r"(?m)^(?=diff --git )", diff) if p.strip()]
    return "".join(p for p in parts if want & set(chunk_files(p)))


def lost_files(res: ReviewResult) -> list[str]:
    """Every file of every chunk ``res`` did not review, each once."""
    return list(dict.fromkeys(f for u in res.unreviewed for f in u.get("files") or ()))


def fold(first: ReviewResult, second: ReviewResult) -> None:
    """Fold ``second``'s review of ``first``'s unreviewed files into ``first``, in ``first``'s
    own chunk numbering (a later `--chunk` re-run keys on it). A chunk counts as recovered when
    ``second`` reviewed something and none of the chunk's files is among its own lost ones."""
    still_lost = set(lost_files(second)) if second.chunks_reviewed else None
    original = list(first.unreviewed)
    recovered, kept = [], []
    for u in original:
        files = u.get("files") or []
        if still_lost is not None and files and not (set(files) & still_lost):
            recovered.append(u["chunk"])
        else:
            mine = next((x for x in second.unreviewed if set(x.get("files") or ()) & set(files)), None)
            why = (mine or {}).get("reason") or second.reason or "no review"
            kept.append({**u, "reason": f"{u['reason']} | retried on {second.reviewer}: {why}"})
    first.retried.append(
        {
            "reviewer": second.reviewer,
            "model": second.model,
            "family": second.family,
            "status": second.label,
            "files": lost_files(first),
            "recovered": recovered,
            "first_try": [{"chunk": u["chunk"], "reason": u["reason"]} for u in original],
        }
    )
    # A finding is numbered in the chunk of the first cut that holds its file, recovered or not
    # (a later `--chunk N` re-run replaces chunk N's findings); an unplaceable one in the first.
    owner = {f: u["chunk"] for u in reversed(original) for f in u["files"]}
    for f in second.findings:
        path = f.location.split(":")[0].strip()
        f.chunk = owner.get(path, original[0]["chunk"])
    first.findings.extend(second.findings)
    if not recovered:
        first.unreviewed = kept
        return
    first.reviewed = sorted({*first.reviewed, *recovered})
    first.chunks_reviewed = len(first.reviewed)
    first.unreviewed = kept
    if not kept and first.chunks_reviewed >= first.chunks_total:
        first.status, first.reason = REVIEWED, ""
    else:
        first.status = PARTIAL
        first.reason = f"{len(kept)} of {first.chunks_total} chunk(s) not reviewed:\n" + "\n".join(
            f"  chunk {u['chunk']}/{first.chunks_total} ({', '.join(u['files'])}): {u['reason']}"
            for u in kept
        )
