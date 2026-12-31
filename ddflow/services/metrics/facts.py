"""What the event log says about each item, folded once for every metrics view.

Pure: ``collect(events, state)`` reads no clock and no disk. Times are epoch seconds read
with ``progress.epoch`` (the one timestamp reader); an event whose time does not parse is
left out rather than dated 1970. Nothing here is a statistic: ``summary``, ``forecast``,
``retro``, ``skips`` and ``grid`` each take the facts they need.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from ...config import Config
from ...core import progress as PR
from ...core.digest import REDACTED
from ...core.events import Event
from ...core.facts import Facts, Finding, Landing, Lease, Outcome, Span
from ...core.model import State
from ...core.schedule import inherited_deps
from ..logblobs import value as _blob_value

#: gate.* kinds that are a verdict on a gate (not `started` or `out_of_order`).
OUTCOMES = ("passed", "failed", "skipped", "unavailable", "partial")
#: Events that open or close a hold on an item.
LEASE_KINDS = frozenset(
    {"lease.acquired", "lease.released", "lease.expired", "item.abandoned", "item.completed"}
)
#: What a forecast reads: when items were filed, claimed and done, and what they waited for.
SPAN_KINDS = LEASE_KINDS | {"task.added", "phase.added", "lease.waiting"}
#: A redaction marker left where a gate id belongs: the current `[REDACTED]` / `[REDACTED:key-N]`
#: forms and the legacy `[REDACTED:redaction-failed]` a redaction failure once wrote in place
#: of the gate (bug Befd5e5baa3). Its hyphen puts the legacy kind outside `core.digest.MARKER`'s
#: `[a-z0-9_]*` grammar, so the gate-name grammar is the union.
_CENSORED_GATE = re.compile(r"\[REDACTED(?::[a-z0-9_-]*)?\]")


def _ordered(events: Sequence[Event]) -> list[tuple[float, Event]]:
    stamped = [(PR.epoch(e.ts), e) for e in events]
    return sorted(((t, e) for t, e in stamped if t > 0), key=lambda p: (p[0], p[1].lamport))


def _float(value) -> float | None:
    ok = isinstance(value, int | float) and not isinstance(value, bool) and value >= 0
    return float(value) if ok else None


def _changed_lines(evidence: dict) -> int | None:
    stat = evidence.get("diff_stat")
    if not isinstance(stat, dict):
        return None
    parts = [_float(stat.get("insertions")), _float(stat.get("deletions"))]
    return (
        int(sum(p for p in parts if p is not None)) if any(p is not None for p in parts) else None
    )


def _gate_name(gate: object) -> str | None:
    """``gate`` as a real gate id, or None when absent; a redaction marker is not a gate name
    (the log censored it), so it reads as the stable `[REDACTED]` marker (bug B829400ae7e)."""
    if not isinstance(gate, str) or not gate:
        return None
    return REDACTED if _CENSORED_GATE.fullmatch(gate) else gate


def _outcome(at: float, ev: Event) -> Outcome | None:
    verdict = ev.kind.partition(".")[2]
    d = ev.data if isinstance(ev.data, dict) else {}
    gate = _gate_name(d.get("gate"))
    if verdict not in OUTCOMES or gate is None:
        return None
    evidence = d.get("evidence") if isinstance(d.get("evidence"), dict) else {}
    model = evidence.get("model")
    return Outcome(
        item=ev.subject,
        gate=gate,
        kind=verdict,
        at=at,
        by=str(d.get("by") or ev.agent or ""),
        model=model if isinstance(model, str) else "",
        reason=str(d.get("reason") or ""),
        elapsed_s=_float(evidence.get("elapsed_s")),
        waited_s=_float(evidence.get("waited_s")),
        changed_lines=_changed_lines(evidence),
        tier=str(evidence.get("independence_tier") or ""),
        round=_round_number(evidence),
        tree_sha=str(evidence.get("tree_sha") or evidence.get("reviewed_head") or ""),
        review_id=str(evidence.get("review_id") or ""),
        note=str(_blob_value(evidence, "note") or ""),
        combined_gates=tuple(
            g for g in (evidence.get("combined_gates") or ()) if isinstance(g, str)
        ),
    )


def _round_number(evidence: dict) -> int | None:
    """A review round's number from its evidence (``round`` else ``rounds``), None for none."""
    v = _float(evidence.get("round"))
    if v is None:
        v = _float(evidence.get("rounds"))
    return int(v) if v is not None else None


def _lease_event(facts: Facts, span: Span, at: float, ev: Event, held: dict[str, Lease]) -> None:
    d = ev.data if isinstance(ev.data, dict) else {}
    if ev.kind == "lease.acquired":
        holder = str(d.get("holder") or ev.agent)
        span.claims.append((at, holder))
        globs = d.get("globs") if isinstance(d.get("globs"), list) else []
        if ev.subject in held:  # a re-claim closes the earlier hold
            held.pop(ev.subject).end = at
        lease = Lease(ev.subject, holder, at, None, tuple(g for g in globs if isinstance(g, str)))
        held[ev.subject] = lease
        facts.leases.append(lease)
    elif ev.subject in held:  # released, expired, abandoned, completed: the hold ends
        held.pop(ev.subject).end = at


def _finding(at: float, ev: Event) -> Finding:
    d = ev.data if isinstance(ev.data, dict) else {}
    return Finding(
        ev.subject,
        str(d.get("gate") or ""),
        str(d.get("severity") or ""),
        str(d.get("verdict") or ""),
        at,
    )


def _span(facts: Facts, item: str) -> Span:
    """The span of ``item``, made only the first time it is met."""
    span = facts.spans.get(item)
    if span is None:
        span = facts.spans[item] = Span(item)
    return span


def _absorb(facts: Facts, at: float, ev: Event, held: dict[str, Lease]) -> None:
    kind, d = ev.kind, ev.data if isinstance(ev.data, dict) else {}
    span = _span(facts, ev.subject)
    if kind in ("task.added", "phase.added"):
        span.added_at = span.added_at if span.added_at is not None else at
    elif kind in LEASE_KINDS:
        if kind == "item.completed":
            span.completed_at = span.completed_at if span.completed_at is not None else at
        _lease_event(facts, span, at, ev, held)
    elif kind == "gate.started" and isinstance(d.get("gate"), str):
        facts.starts.setdefault((ev.subject, d["gate"]), []).append(at)
    elif kind == "lease.waiting":
        since = _float(d.get("at"))
        facts.waits.setdefault(ev.subject, []).append(since if since is not None else at)
    elif kind == "worktree.merged":
        facts.merges.setdefault(ev.subject, []).append(at)
        facts.landings.setdefault(ev.subject, []).append(
            Landing(
                at,
                *(str(d.get(k) or "") for k in ("landed_before", "landed_after", "branch_head")),
            )
        )
    elif kind == "bug.found" and isinstance(d.get("item"), str) and d["item"]:
        facts.bugs.append((d["item"], at))
    elif kind == "review.triaged":
        facts.findings.append(_finding(at, ev))
    elif kind.startswith("gate."):
        out = _outcome(at, ev)
        if out is not None:
            facts.outcomes.append(out)


def _dependencies_done(facts: Facts, state: State, cfg: Config | None = None) -> None:
    """``ready_at``: the latest first-completion among every dependency that binds the item
    (its own and its ancestors'), floored at its filing. None when a dependency has no
    completion event (imported as done, or still open): then the wait is not known."""
    for item_id, span in facts.spans.items():
        it = state.items.get(item_id)
        if it is None or span.added_at is None:
            continue
        span.kind = it.kind
        times: list[float] = [span.added_at]
        for _owner, dep in inherited_deps(state, it, cfg):
            done = facts.spans.get(dep)
            if done is None or done.completed_at is None:
                times = []
                break
            times.append(done.completed_at)
        span.ready_at = max(times) if times else None


def collect(
    events: Sequence[Event], state: State, now: float | None = None, cfg: Config | None = None
) -> Facts:
    """Fold ``events`` into ``Facts``. ``now`` closes the leases still held (None: they stay
    open, and callers treat an open end as 'until the facts were read')."""
    facts = Facts(state=state)
    held: dict[str, Lease] = {}
    for at, ev in _ordered(events):
        facts.agents.setdefault(ev.agent, []).append(at)
        _absorb(facts, at, ev, held)
    _dependencies_done(facts, state, cfg)
    for lease in held.values():
        lease.end = now
    return facts


def collect_spans(
    events: Sequence[Event], state: State, now: float | None = None, cfg: Config | None = None
) -> Facts:
    """`collect` from the few kinds a forecast needs (`SPAN_KINDS`): the spans of every filed or claimed
    item, the leases and the waits, and none of the gate, review, merge or agent facts. On a long log
    most events are of other kinds, and their times are not even read (Bcad31cca5f)."""
    return collect([e for e in events if e.kind in SPAN_KINDS], state, now, cfg)
