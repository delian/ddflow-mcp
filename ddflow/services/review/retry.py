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


def _split(original: list[dict[str, Any]], second: ReviewResult) -> tuple[list[int], list[dict]]:
    """(recovered chunk numbers, still-unreviewed entries) once ``second`` has answered: a chunk
    is recovered when ``second`` reviewed something and none of the chunk's files is among its
    own lost ones; each kept entry says why ``second`` lost ITS files too."""
    still_lost = set(lost_files(second)) if second.chunks_reviewed else None
    recovered: list[int] = []
    kept: list[dict] = []
    for u in original:
        files = u.get("files") or []
        if still_lost is not None and files and not (set(files) & still_lost):
            recovered.append(u["chunk"])
            continue
        mine = next((x for x in second.unreviewed if set(x.get("files") or ()) & set(files)), None)
        why = (mine or {}).get("reason") or second.reason or "no review"
        kept.append({**u, "reason": f"{u['reason']} | retried on {second.reviewer}: {why}"})
    return recovered, kept


def _stamp_chunks(original: list[dict[str, Any]], second: ReviewResult) -> None:
    """Number ``second``'s findings in the chunk of the first cut that holds their file,
    recovered or not (a later `--chunk N` re-run replaces chunk N's findings); an unplaceable
    one goes in the first."""
    owner = {f: u["chunk"] for u in reversed(original) for f in u["files"]}
    for f in second.findings:
        f.chunk = owner.get(f.location.split(":")[0].strip(), original[0]["chunk"])


def fold(first: ReviewResult, second: ReviewResult) -> None:
    """Fold ``second``'s review of ``first``'s unreviewed files into ``first``, in ``first``'s
    own chunk numbering (a later `--chunk` re-run keys on it), and record the retry on it."""
    original = list(first.unreviewed)
    recovered, kept = _split(original, second)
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
    first.origin.setdefault("retries", []).append({"reviewer": second.reviewer, **second.origin})
    _stamp_chunks(original, second)
    first.findings.extend(second.findings)
    first.unreviewed = kept
    if not recovered:
        return
    first.reviewed = sorted({*first.reviewed, *recovered})
    first.chunks_reviewed = len(first.reviewed)
    if not kept and first.chunks_reviewed >= first.chunks_total:
        first.status, first.reason = REVIEWED, ""
        return
    first.status = PARTIAL
    first.reason = f"{len(kept)} of {first.chunks_total} chunk(s) not reviewed:\n" + "\n".join(
        f"  chunk {u['chunk']}/{first.chunks_total} ({', '.join(u['files'])}): {u['reason']}"
        for u in kept
    )


def suppliers(res: ReviewResult) -> list[dict[str, Any]]:
    """Who reviewed which counted chunks of ``res``, when more than its own reviewer did; [] else. The
    independence of such a review is that of its weakest supplier (B-review-independence-by-piece)."""
    if not getattr(res, "retried", None):
        return []
    rows, left = [], set(res.reviewed)
    for r in reversed(res.retried):  # the last one that reviewed a chunk is the one that counts
        if chunks := sorted(left & set(r["recovered"])):
            rows.append({k: r[k] for k in ("reviewer", "model", "family")} | {"chunks": chunks})
            left -= set(chunks)
    own = {"reviewer": res.reviewer, "model": res.model, "family": res.family}
    if rows and left:
        rows.append({**own, "chunks": sorted(left)})
    return rows[::-1]


def carried(prior: dict[str, Any], again: set[int]) -> list[dict[str, Any]]:
    """The retries on record in ``prior``, less the chunks ``again`` that are reviewed anew."""
    rows = prior.get("chunk_retry")
    return [
        {**r, "recovered": [n for n in r["recovered"] if n not in again]}
        for r in (rows if isinstance(rows, list) else ())
    ]
