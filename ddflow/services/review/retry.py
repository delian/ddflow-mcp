"""Chunks a reviewer could not review: what a round charges, and the retry on another reviewer
(B-review-rounds-wasted-on-truncated-output).

A reviewer that spends its tokens reasoning (TRUNCATED), is out of quota or is killed leaves
chunks "NOT reviewed". Such a round must not use up the review budget, and the lost chunks get
ONE more try on another reviewer of the gate before the round ends. `classify_exhaustion` tells when it
is the reviewer's own quota or login, and not the chunk, that stands in the way."""

from __future__ import annotations

import re
from typing import Any

from .engine import chunk_files
from .model import PARTIAL, REVIEWED, ReviewResult

#: A reply or transport error that says the REVIEWER's own quota/exhaustion wall was hit --
#: the account pays, not the diff's shape. Shedding sends the gate to a DIFFERENT endpoint
#: (a different account), which fixing the chunk size, the timeout or the key cannot.
#: Deliberately NOT the token-budget truncation `_truncated` (a chunk lost to its OWN size,
#: retried in halves): that is the diff's shape, not the endpoint's account. Account walls
#: are named: an HTTP 403/429 status code (with or without an `HTTP/1.1` prefix, e.g.
#: httpx's bare ``403 Forbidden``), the word `quota` (a token, so "insufficient_quota" and
#: "exceeded your quota" match but "quotation" does not), and a `rate`/`usage`/`request`/
#: `concurrency` limit (space/tab/hyphen/underscore separator, the endpoint's account). A
#: BARE "limit exceeded" is NOT a signal: a `max_tokens`/context limit is the chunk's own
#: shape, not the endpoint. An account that is not let in -- HTTP 401 (a refused key),
#: HTTP 402 (unpaid credits) or a CLI's "authentication required" -- is the same wall: no
#: chunk can get past it, and it used to be called afresh for every chunk of every round
#: (B-review-retry-exceeds-request-cut-and-truncates-2026-12-09). Those codes count only
#: in a status shape -- after `HTTP` (`HTTP 401`, `HTTP/2 401`), after `error code`
#: (`Error code: 402 - ...`, an SDK's wording) or before their reason phrase
#: (`401 Unauthorized`, `402 Payment Required`) -- so a bare 401 (a line number, a size)
#: is no signal. Only error text is classified, never a review's body (`_settle` reads the
#: unreviewed chunks' reasons).
_EXHAUSTION_RE = re.compile(
    r"HTTP(?:/\d(?:\.\d)?)?\s*(?:401|402|403|429)\b|\b(?:403|429)\b|"
    r"\berror[ \t_-]?code:?\s*(?:401|402)\b|\b(?:401\s+unauthori[sz]ed|402\s+payment[ \t_-]required)\b|"
    r"\b(?:authentication|payment)[ \t_-]required\b|"
    r"(?<![A-Za-z])quota(?![A-Za-z])|\b(?:rate|usage|request|concurrency)[ \t_-]?limits?(?![A-Za-z])",
    re.IGNORECASE,
)


def classify_exhaustion(text: str) -> str:
    """A non-empty reason when ``text`` says a REVIEWER hit its own quota/exhaustion wall.

    ``"HTTP 403"``, ``"quota"``, ``"rate limit"``, ``"rate limit exceeded"`` -- the signal
    that the endpoint's account (a 5-hour limit, an exhausted key) can no longer review,
    which no chunk tuning fixes and a different reviewer endpoint might. This is the marker
    the failover shed reads, and `doctor` reports, instead of the gate being silently
    `unavailable`. ``""`` for anything else: a clipped reply, an off-contract answer, a
    chunk too large for ``max_tokens`` -- a BARE "limit exceeded" counts as nothing, since
    it cannot be told from the chunk's own ``max_tokens``/context limit.
    """
    m = _EXHAUSTION_RE.search(text or "")
    if not m:
        return ""
    hit = m.group(0)
    return hit.upper() if hit.upper().startswith("HTTP") else " ".join(hit.split()).lower()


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
