"""``ddflow metrics``: cycle time, gate time, review rounds, outcome rates, waits, rework.

Every figure is derived from the facts the log gives (``facts.collect``). A figure with
fewer than ``[metrics] min_samples`` samples, or one the log cannot support, is None and
named under ``unavailable``: never a zero.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from functools import lru_cache

from ...core import globs as G
from ...core import progress as PR
from ...core.digest import REDACTED
from ..kindpipeline import kind_pipelines
from .facts import Lease, Outcome, Span
from .providers import Context, dimension_names, key_for, run_providers
from .stats import rate, stat

VERDICTS = ("passed", "failed", "partial", "unavailable", "skipped")
#: Verdicts that ran the gate (a skip did not): the ones a duration belongs to.
RAN = ("passed", "failed", "partial", "unavailable")


def completed_spans(ctx: Context) -> list[Span]:
    """Spans finished inside the view that were claimed before they finished."""
    return [
        s
        for s in ctx.facts.spans.values()
        if s.cycle_s is not None and ctx.in_scope(s.item, s.completed_at)
    ]


def scoped_outcomes(ctx: Context) -> list[Outcome]:
    return [o for o in ctx.facts.outcomes if ctx.in_scope(o.item, o.at)]


def _timed(ctx: Context) -> list[tuple[Outcome, float | None]]:
    """(outcome, its duration or None) for each RAN, in-scope outcome in time order: the span
    from the latest ``gate.started`` since the item's previous verdict on that gate, else the
    outcome's own ``elapsed_s``, else None (untimed). `gate_durations` and `build` read this
    ONE scan two ways (timed durations / the untimed count), so the two cannot drift (B28537b615d)."""
    out: list[tuple[Outcome, float | None]] = []
    last_verdict: dict[tuple[str, str], float] = {}
    for o in sorted(ctx.facts.outcomes, key=lambda o: o.at):
        key = (o.item, o.gate)
        floor = last_verdict.get(key, 0.0)
        last_verdict[key] = o.at
        if o.kind not in RAN or not ctx.in_scope(o.item, o.at):
            continue
        began = [t for t in ctx.facts.starts.get(key, ()) if floor <= t <= o.at]
        if began:
            out.append((o, o.at - max(began)))
        elif o.elapsed_s is not None:
            out.append((o, o.elapsed_s))
        else:
            out.append((o, None))
    return out


def gate_durations(ctx: Context) -> list[tuple[Outcome, float]]:
    """(outcome, seconds from its gate starting to the verdict). The start is the latest
    ``gate.started`` since the item's previous verdict on that gate; failing that, a
    review's own recorded ``elapsed_s``. An outcome with neither has no duration."""
    return [(o, secs) for o, secs in _timed(ctx) if secs is not None]


def gate_waits(ctx: Context) -> dict[str, list[float]]:
    """gate -> seconds each of its runs spent queued for the host lock (its ``waited_s``
    evidence). A run with no figure (an older log, a gate that took no lock) has no sample:
    never a zero."""
    out: dict[str, list[float]] = defaultdict(list)
    for o in scoped_outcomes(ctx):
        if o.kind in RAN and o.waited_s is not None:
            out[o.gate].append(o.waited_s)
    return out


def review_rounds(ctx: Context) -> list[int]:
    """Review verdicts per item completed inside the view, over its whole life (0 for an item whose reviews were all skipped)."""
    counts: Counter[str] = Counter(
        o.item for o in ctx.facts.outcomes if o.gate in PR.REVIEW_GATES and o.kind in RAN
    )
    return [counts.get(s.item, 0) for s in completed_spans(ctx)]


def _gate_aliases(ctx: Context) -> dict[str, str]:
    """Raw historical gate id -> its display row, for ids no configured workflow knows.

    The event log survives configuration changes and old recording bugs. Its arbitrary ids are
    evidence for an aggregate ``other`` row, not a reason to invent project gates. The effective
    kind pipelines share the lookup the rest of the service uses; required and merge checks name
    real gates too, even when no current pipeline runs them. A redaction marker is explicitly not
    a gate id and keeps its stable privacy placeholder (B829400ae7e).
    """
    g = ctx.cfg.gates
    known = {gid for ids in kind_pipelines(ctx.cfg).values() for gid in ids}
    for ids in g.kind_pipelines.values():
        known.update(ids)
    if ctx.cfg.flow.environments:
        known.update(g.promotion_pipeline)
    known.update(g.merge_blocked_by_failed)
    known.update(g.required)
    unknown = {o.gate for o in scoped_outcomes(ctx) if o.gate not in known and o.gate != REDACTED}
    if not unknown:
        return {}
    label = f"other ({len(unknown)} {'name' if len(unknown) == 1 else 'names'})"
    return dict.fromkeys(unknown, label)


def outcome_table(ctx: Context, group_by: str) -> list[dict]:
    """Verdict counts and failure, skip and unavailable rates per group of ``group_by``."""
    minimum = int(ctx.cfg.metrics.min_samples)
    aliases = _gate_aliases(ctx) if group_by == "gate" else {}
    groups: dict[str, Counter] = defaultdict(Counter)
    for o in scoped_outcomes(ctx):
        if key := key_for(group_by, o, ctx):  # a dimension that does not apply gives ''
            groups[aliases.get(key, key)][o.kind] += 1
    rows = []
    for name, c in sorted(groups.items()):
        total = sum(c.values())
        ran = sum(c[v] for v in RAN)
        rows.append(
            {
                "group": name,
                "n": total,
                **{v: c.get(v, 0) for v in VERDICTS},
                "pass_rate": rate(c["passed"], total, minimum),
                "failure_rate": rate(c["failed"], total, minimum),
                "partial_rate": rate(c["partial"], total, minimum),
                "skip_rate": rate(c["skipped"], total, minimum),
                "unavailable_rate": rate(c["unavailable"], ran, minimum),
            }
        )
    return rows


def queue_waits(ctx: Context) -> list[float]:
    """Ready (every dependency done) to first claimed, per item. An item claimed before it
    was ready waited for nothing and has no sample; so does one whose readiness the log
    does not date."""
    waits = []
    for s in ctx.facts.spans.values():
        if s.ready_at is None or s.first_claim is None or not ctx.in_scope(s.item, s.first_claim):
            continue
        if s.first_claim >= s.ready_at:
            waits.append(s.first_claim - s.ready_at)
    return waits


@lru_cache(maxsize=65536)
def _clash(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    return any(G.overlap(x, y) for x in a for y in b)


def _union_s(spans: Iterable[tuple[float, float]]) -> float:
    total, edge = 0.0, float("-inf")
    for start, end in sorted(spans):
        start = max(start, edge)  # noqa: PLW2901
        if end > start:
            total += end - start
            edge = end
    return total


def lease_waits(ctx: Context) -> list[float]:
    """Of each item's queue wait, the seconds another holder's lease on overlapping globs
    was live: the part of the wait a glob conflict explains. An item with no recorded globs
    has no sample."""
    by_item: dict[str, Lease] = {}
    for lease in ctx.facts.leases:
        by_item.setdefault(lease.item, lease)
    out = []
    for s in ctx.facts.spans.values():
        mine = by_item.get(s.item)
        if s.ready_at is None or s.first_claim is None or mine is None or not mine.globs:
            continue
        if s.first_claim <= s.ready_at or not ctx.in_scope(s.item, s.first_claim):
            continue
        lo, hi = s.ready_at, s.first_claim
        clipped = []
        for ls in ctx.facts.leases:
            end = ls.end if ls.end is not None else ctx.now
            if ls.item == s.item or not ls.globs or ls.start >= hi or end <= lo:
                continue  # not live inside the wait
            if _clash(mine.globs, ls.globs):
                clipped.append((max(lo, ls.start), min(hi, end)))
        out.append(_union_s(clipped))
    return out


def rework(ctx: Context) -> tuple[int, int]:
    """(completed items in the view, those a bug was filed against after they completed)."""
    done = [
        s
        for s in ctx.facts.spans.values()
        if s.completed_at and ctx.in_scope(s.item, s.completed_at)
    ]
    hit = {
        s.item
        for s in done
        if any(item == s.item and at > (s.completed_at or 0) for item, at in ctx.facts.bugs)
    }
    return len(done), len(hit)


def build(ctx: Context, group_by: str = "gate") -> dict:
    """The whole ``metrics`` summary as plain data."""
    minimum = int(ctx.cfg.metrics.min_samples)
    if group_by not in dimension_names():
        raise ValueError(f"unknown group-by {group_by!r}: one of {', '.join(dimension_names())}")
    unavailable: dict[str, str] = {}

    def need(name: str, values: list, what: str, unit: str = "s") -> dict:
        s = stat(values, minimum, unit=unit)
        if s["n"] < max(minimum, 1):
            unavailable[name] = f"{s['n']} {what}, need {minimum}"
        return s

    cycle = need("cycle_time", [s.cycle_s for s in completed_spans(ctx)], "completed items")
    timed = _timed(ctx)
    aliases = _gate_aliases(ctx)
    per_gate: dict[str, list[float]] = defaultdict(list)
    untimed: dict[str, int] = defaultdict(int)
    for o, secs in timed:
        name = aliases.get(o.gate, o.gate)
        if secs is None:
            untimed[name] += 1
        else:
            per_gate[name].append(secs)
    waits: dict[str, list[float]] = defaultdict(list)
    for gate, samples in gate_waits(ctx).items():
        waits[aliases.get(gate, gate)].extend(samples)
    gate_time = [
        {
            "gate": g,
            **stat(per_gate.get(g, []), minimum),
            # RAN outcomes this gate's duration figure left out (no started, no elapsed_s).
            # A gate with ONLY untimed outcomes still appears (over its untimed count), so a
            # window whose runs were all hand/ci-run recorded is named, not silently dropped.
            "untimed": untimed.get(g, 0),
            **{f"wait_{k}": x for k, x in stat(waits.get(g, []), minimum).items()},
        }
        for g in sorted(set(per_gate) | set(untimed))
    ]
    if not any(r["p50_s"] is not None for r in gate_time):
        unavailable["gate_time"] = f"no gate with {minimum} timed runs"
    rounds = [float(n) for n in review_rounds(ctx)]
    rounds_stat = need("review_rounds", rounds, "completed items", "rounds")
    done, hit = rework(ctx)
    rework_rate = rate(hit, done, minimum)
    if rework_rate is None:
        unavailable["rework"] = f"{done} completed items, need {minimum}"
    providers, failed = run_providers(ctx)
    for name, why in failed.items():
        unavailable[f"provider:{name}"] = why
    table = outcome_table(ctx, group_by)
    if not any(r["failure_rate"] is not None for r in table):
        unavailable["outcomes"] = f"no {group_by} with {minimum} verdicts"
    return {
        "group_by": group_by,
        "cycle_time": cycle,
        "gate_time": gate_time,
        "review_rounds": rounds_stat,
        "outcomes": table,
        "queue_wait": need("queue_wait", queue_waits(ctx), "items with a dated wait"),
        "lease_wait": need("lease_wait", lease_waits(ctx), "items with recorded globs"),
        "rework": {"completed": done, "reworked": hit, "rate": rework_rate},
        "providers": providers,
        "unavailable": unavailable,
    }


def has_figures(data: dict) -> bool:
    """Whether any figure at all could be computed (else the answer is exit 2)."""
    return (
        data["cycle_time"]["p50_s"] is not None
        or any(r["p50_s"] is not None for r in data["gate_time"])
        or data["review_rounds"]["p50_rounds"] is not None
        or data["queue_wait"]["p50_s"] is not None
        or data["lease_wait"]["p50_s"] is not None
        or data["rework"]["rate"] is not None
        or any(r["failure_rate"] is not None for r in data["outcomes"])
        or any(r.get("value") is not None for r in data["providers"])
    )
