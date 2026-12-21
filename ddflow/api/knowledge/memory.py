"""Operational memory: facts about this machine and repository."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import ddflow.api._dedupe as DD

from ...config import csv_list
from ...core import ids as IDS
from ...core import outcome as O
from ...core.redact import SUPERSEDED_MARKER, strip_private
from ...services import searchcore as SC
from ...services.logview import transaction_state, used_now, view_events
from .._base import _load
from .lessons import _store


def _with_spans(out: O.Outcome, spans: int) -> O.Outcome:
    """``out`` saying how many `<private>` spans the words lost, when any."""
    if spans:
        out.data["private_spans"] = spans
    return out


# -- operational memory ------------------------------------------------------------------


def memory_add(
    repo: Path,
    text: str,
    *,
    tags: str = "",
    id: str = "",
    answer: DD.Answer | None = None,
    agent: str = "",
) -> O.Outcome:
    """Remember one operational fact about this machine, repository or working state.

    Refused over `[memory] max_chars`, not truncated: a memory cut mid-sentence says
    something its author did not, and the refusal tells them to write a lesson or a
    journal note instead -- which is what a paragraph is.
    """
    log, cfg, st = _load(repo, agent)
    text, spans = strip_private(text or "")
    tags, tag_spans = strip_private(tags or "")
    id = strip_private(id or "")[0]  # a chosen id is a subject: never a span
    spans += tag_spans
    text = " ".join(text.split())
    if not text:
        return O.failed("memory.recorded", "a memory needs text", id="")
    limit = cfg.memory.max_chars
    if len(text) > limit:
        return O.failed(
            "memory.recorded",
            f"{len(text)} characters is over [memory] max_chars ({limit}). A memory is ONE "
            f"operational fact; a rule belongs in `lesson add`, what happened in "
            f"`session note`.",
            id="",
        )
    minted = IDS.mint(cfg, st, "memory", events=log.read_all, given=id, hash_parts=(text,))
    mid = minted.id
    chk = DD.check_add(
        repo,
        log,
        cfg,
        st,
        DD.Record(kind="memory", event_kind="memory.recorded", rid=mid, body=text),
        answer,
    )
    if chk.refusal is not None:
        return chk.refusal
    if chk.extension:
        return _with_spans(DD.extend(log, cfg, chk, "memory.recorded"), spans)
    data: dict[str, Any] = {"text": text, **IDS.key_field(minted), **chk.fields}
    if tags:
        # Only when given: the fold MERGES, keeping a field the event omits, and an
        # always-present `tags: []` made correcting a fact by `--id` wipe its tags
        # (cross-family critic).
        data["tags"] = csv_list(tags)
    with transaction_state(log):
        minted = IDS.confirm(cfg, "memory", minted, used=used_now(log), hash_parts=(text,))
        prior_events, redacted_now = _prior_memory_state(log, mid) if id else ([], set())
        log.append("memory.recorded", mid, data | IDS.key_field(minted))
        if id:  # a superseding add (an explicit --id): redact every prior event the LIVE log sees
            for prior in prior_events:
                # Redact each superseded memory.recorded event, so a stale or private copy of an
                # older text does not survive (bug B-memory-rerecord-keeps-old-text-in-log), each
                # audited (D-event-log-redaction-forward). Skip an event only when its text is
                # ALREADY the redaction marker and an audit names it; both were read under the lock.
                if prior.data.get("text") == SUPERSEDED_MARKER and prior.id in redacted_now:
                    continue
                _original, redacted = log.redact_event_text(prior.id, "text", SUPERSEDED_MARKER)
                log.append(
                    "memory.redacted",
                    mid,
                    {"event": redacted.id, "reason": "superseded by a memory re-record"},
                )
        DD.after_add(log, cfg, mid, chk)
    # `replaced` is decided from the log read under the lock, not the pre-lock snapshot, so it is
    # true exactly when a prior record was actually superseded -- even under a concurrent re-record.
    replaced = bool(id) and bool(prior_events)
    extra = {"private_spans": spans} if spans else {}
    return O.ok("memory.recorded", id=mid, replaced=replaced, **extra, **chk.data())


def _prior_memory_state(log, mid: str) -> tuple[list, set[str]]:
    """``memory.recorded`` events for ``mid`` (oldest first) and the event ids already audited
    redacted, both read from the log NOW, so the set is fresh for the process holding the lock."""
    mem_events: list = []
    redacted: set[str] = set()
    for e in view_events(log):
        if e.subject != mid:
            continue
        if e.kind == "memory.recorded":
            mem_events.append(e)
        elif e.kind == "memory.redacted" and isinstance(e.data.get("event"), str):
            redacted.add(e.data["event"])
    return mem_events, redacted


def _memory_row(m) -> dict[str, Any]:
    return {
        "id": m.id,
        "text": m.text,
        "tags": m.tags,
        "at": m.origin_at or m.at,
        "by": m.by,
        "source": m.source,
        "forgotten": m.forgotten,
    }


def _matching(repo: Path, log, cfg, st, query: str, limit: int, include_forgotten: bool) -> list:
    """The memories `query` ranks, best first (the forgotten ones matching it appended)."""
    store = _store(repo, log, cfg)
    # `limit` defaults to ALL here as on the other path; a silent cap of 20 returned
    # a truncated answer presented as complete (roborev 825).
    hits = SC.search_table(store, "memories", query, limit or max(1, len(st.memories)))
    ids = [r["id"] for r in hits]
    rows = [st.memories[i] for i in ids if i in st.memories]
    if include_forgotten:
        # The index holds LIVE memories only, so a forgotten one must be matched
        # here -- or `--all` means nothing whenever `--query` is given (roborev 825).
        terms = [t.lower() for t in query.split() if t]
        rows += [
            m
            for m in st.memories.values()
            if not m.live and any(t in m.text.lower() for t in terms)
        ]
    return rows


def memory_list(
    repo: Path,
    *,
    query: str = "",
    limit: int = 0,
    include_forgotten: bool = False,
    agent: str = "",
) -> O.Outcome:
    """Live memories, newest first; `query` ranks them instead; `include_forgotten` adds
    the ones the project stopped believing.

    Newest first because memory is operational state, and the latest word on "which
    GPUs are free" is the one that matters.
    """
    log, cfg, st = _load(repo, agent)
    if query:
        rows = _matching(repo, log, cfg, st, query, limit, include_forgotten)
    else:
        rows = sorted(
            (m for m in st.memories.values() if include_forgotten or m.live),
            key=lambda m: (m.origin_at or m.at, m.at),
            reverse=True,
        )
        if limit:
            rows = rows[:limit]
    data = {
        "memories": [_memory_row(m) for m in rows],
        "total_live": sum(1 for m in st.memories.values() if m.live),
    }
    if not rows:
        return O.nothing(
            "memory.list", "no memories" + (f" match {query!r}" if query else ""), **data
        )
    return O.ok("memory.list", **data)


def memory_forget(repo: Path, id: str, *, reason: str = "", agent: str = "") -> O.Outcome:
    """Stop believing a memory. It is kept, with the reason -- "we thought X until Y" is
    what stops the next agent re-learning X."""
    log, _cfg, st = _load(repo, agent)
    if not reason.strip():
        return O.failed(
            "memory.forgotten", "--reason is required: why is it no longer true?", id=id
        )
    m = st.memories.get(id)
    if m is None:
        return O.failed("memory.forgotten", f"no such memory {id!r}", id=id)
    if not m.live:
        return O.nothing("memory.forgotten", f"{id} is already forgotten: {m.forgotten}", id=id)
    log.append("memory.forgotten", id, {"reason": reason.strip()})
    return O.ok("memory.forgotten", id=id)
