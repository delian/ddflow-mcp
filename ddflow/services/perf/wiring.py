"""Wire the built perf analyzers into the perf report (B9ef28b308d / SL-wire-perf).

Pure orchestration over ``ctx`` (and optional ``repo`` / test rollup inputs): runs
``core.perfdetect``, ``budgets``, ``flakyrate``, ``prop_flow``, ``prop_tests``, and
``path_effect`` using the ``[perf_metrics]`` knobs on ``ctx.cfg``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ddflow.config_sections.perf_metrics import PerfMetricsConfig
from ddflow.core import perfdetect
from ddflow.services.metrics.providers import Context
from ddflow.services.metrics.summary import gate_durations

from . import budgets, flakyrate, path_effect, prop_flow, prop_tests


def _detect_knobs(pm: PerfMetricsConfig) -> perfdetect.DetectKnobs:
    """Build ``DetectKnobs`` from ``[perf_metrics]`` so every ``detect_*`` knob is honoured."""
    return perfdetect.DetectKnobs(
        detect_min_samples=int(pm.detect_min_samples),
        detect_relative_threshold=float(pm.detect_relative_threshold),
        detect_absolute_floor_s=float(pm.detect_absolute_floor_s),
        detect_persistence_windows=int(pm.detect_persistence_windows),
        detect_creep_alpha=float(pm.detect_creep_alpha),
        detect_creep_threshold=float(pm.detect_creep_threshold),
    )


def _stage_waits(ctx: Context) -> tuple[dict[str, float], list[float], list[float]]:
    """Collect per-item lease waits, all lease waits, and all merge waits in scope."""
    per_item_lease: dict[str, float] = {}
    lease_waits: list[float] = []
    for item, waits in ctx.facts.waits.items():
        span = ctx.facts.spans.get(item)
        if (
            span is not None
            and span.first_claim is not None
            and ctx.in_scope(item, span.first_claim)
        ):
            before = [w for w in waits if w <= span.first_claim]
            if before:
                wait_s = span.first_claim - min(before)
                per_item_lease[item] = wait_s
                lease_waits.append(wait_s)
    merge_waits: list[float] = []
    for item, merged in ctx.facts.merges.items():
        span = ctx.facts.spans.get(item)
        if (
            span is not None
            and span.completed_at is not None
            and span.completed_at <= merged[0]
            and ctx.in_scope(item, span.completed_at)
        ):
            merge_waits.append(merged[0] - span.completed_at)
    return per_item_lease, lease_waits, merge_waits


def budget_findings(
    ctx: Context,
    *,
    test_file_durations: list[float] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run ``budgets.checks`` on gate durations, stage waits, and optional test-file times."""
    pm = ctx.cfg.perf_metrics
    _per_item_lease, lease_waits, merge_waits = _stage_waits(ctx)
    gate_vals = [secs for _o, secs in gate_durations(ctx)]
    measured: dict[str, list[float]] = {}
    if gate_vals:
        measured["gate"] = gate_vals
    if lease_waits:
        measured["stage:lease"] = lease_waits
    if merge_waits:
        measured["stage:merge"] = merge_waits
    if test_file_durations:
        measured["test_file"] = list(test_file_durations)

    findings: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    for chk in budgets.checks(measured, pm):
        if not chk.breach:
            continue
        entry = {
            "kind": "budget",
            "budget": chk.budget,
            "budget_kind": chk.kind,
            "p90_s": chk.p90_s,
            "budget_s": chk.budget_s,
            "n": chk.n,
            "severity": chk.severity,
            "blocks": chk.blocks,
            "next_call": chk.next_call(),
            "because": (
                f"{chk.budget} p90 {chk.p90_s:.1f}s exceeds budget {chk.budget_s:.1f}s (n={chk.n})"
            ),
        }
        findings.append(entry)
        if chk.blocks:
            blocked.append(entry)
    return findings, blocked


def drift_findings(ctx: Context, *, env_key: str = "") -> list[dict[str, Any]]:
    """Run ``perfdetect.detect`` per gate over timed outcomes in scope."""
    knobs = _detect_knobs(ctx.cfg.perf_metrics)
    min_s = max(knobs.detect_min_samples, 2)
    pers = max(knobs.detect_persistence_windows, 1)

    by_gate: dict[str, list[tuple[float, float]]] = {}
    for o, secs in gate_durations(ctx):
        by_gate.setdefault(o.gate, []).append((o.at, secs))

    out: list[dict[str, Any]] = []
    for gate in sorted(by_gate):
        ordered = sorted(by_gate[gate], key=lambda pair: pair[0])
        if len(ordered) < min_s * (pers + 1):
            continue
        split = max(min_s, len(ordered) // 2)
        if len(ordered) - split < min_s * pers:
            split = min_s
        baseline = [s for _t, s in ordered[:split]]
        rest = ordered[split:]
        step = max(min_s, len(rest) // pers)
        windows: list[tuple[float, float, list[float]]] = []
        for idx in range(pers):
            chunk = rest[idx * step : (idx + 1) * step if idx + 1 < pers else len(rest)]
            if len(chunk) >= min_s:
                windows.append((chunk[0][0], chunk[-1][0], [s for _t, s in chunk]))
        hit = perfdetect.detect(f"gate:{gate}", env_key, baseline, windows, cfg=knobs)
        if hit is not None:
            out.append(
                {
                    "kind": "drift",
                    "series": hit.series,
                    "env": hit.env,
                    "median_s": hit.median_s,
                    "effect_size": hit.effect_size,
                    "absolute_s": hit.absolute_s,
                    "sample_size": hit.sample_size,
                    "because": (
                        f"{hit.series} median {hit.median_s:.1f}s (+{hit.absolute_s:.1f}s over baseline, n={hit.sample_size})"
                    ),
                }
            )
    return out


def flow_findings(ctx: Context) -> list[dict[str, Any]]:
    """Run ``prop_flow`` proposals over the window's stage waits."""
    pm = ctx.cfg.perf_metrics
    per_item_lease, _lease_waits, _merge_waits = _stage_waits(ctx)
    out: list[dict[str, Any]] = []
    p = prop_flow.propose_narrow_globs(per_item_lease, pm)
    if p is not None:
        out.append(
            {
                "kind": "proposal",
                "proposal_kind": p.kind,
                "advice": p.advice,
                "evidence": p.evidence,
                "because": p.because,
                "next_call": p.next_call(),
            }
        )
    return out


def test_findings(
    ctx: Context,
    *,
    test_rollup: dict | None = None,
    file_sizes: dict[str, int] | None = None,
    selection_runs: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Run ``prop_tests`` proposals when test rollup or selection runs are provided."""
    pm = ctx.cfg.perf_metrics
    out: list[dict[str, Any]] = []
    if test_rollup is not None:
        max_bytes = int(ctx.cfg.quality.max_file_bytes)
        for p in prop_tests.propose_split_files(
            test_rollup, sizes=file_sizes, max_file_bytes=max_bytes, cfg=pm
        ):
            out.append(
                {
                    "kind": "proposal",
                    "proposal_kind": p.kind,
                    "advice": p.advice,
                    "evidence": p.evidence,
                    "sample_size": p.sample_size,
                    "effect_size": p.effect_size,
                    "because": p.because,
                    "next_call": p.next_call(),
                }
            )
        shard_or_workers = prop_tests.propose_shard_or_workers(test_rollup, cfg=pm)
        if shard_or_workers is not None:
            out.append(
                {
                    "kind": "proposal",
                    "proposal_kind": shard_or_workers.kind,
                    "advice": shard_or_workers.advice,
                    "evidence": shard_or_workers.evidence,
                    "sample_size": shard_or_workers.sample_size,
                    "effect_size": shard_or_workers.effect_size,
                    "because": shard_or_workers.because,
                    "next_call": shard_or_workers.next_call(),
                }
            )
    if selection_runs is not None:
        sel = prop_tests.propose_selection(selection_runs, cfg=pm)
        if sel is not None:
            out.append(
                {
                    "kind": "proposal",
                    "proposal_kind": sel.kind,
                    "advice": sel.advice,
                    "evidence": sel.evidence,
                    "sample_size": sel.sample_size,
                    "effect_size": sel.effect_size,
                    "because": sel.because,
                    "next_call": sel.next_call(),
                }
            )
    return out


def flaky_section(ctx: Context, repo: Path | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read ``flakyrate.report`` for ``repo`` and turn quarantine proposals into findings."""
    if repo is None:
        return {}, []
    view = flakyrate.report(repo, now=ctx.now, perf_metrics=ctx.cfg.perf_metrics)
    if view.get("unavailable"):
        return view, []
    findings = [
        {
            "kind": "quarantine",
            **p,
            "because": f"{p['test']} flaked {p['flakes']} times in window",
        }
        for p in view.get("proposals", [])
    ]
    return view, findings


def analyze(
    ctx: Context,
    *,
    repo: Path | None = None,
    test_rollup: dict | None = None,
    file_sizes: dict[str, int] | None = None,
    selection_runs: list[dict[str, Any]] | None = None,
    env_key: str = "",
) -> dict[str, Any]:
    """Run all wired perf analyzers and return findings, blocked refusals, path_effect, and flaky_rate."""
    test_file_durations = (
        [
            float(v)
            for v in (test_rollup.get("per_file") or {}).values()
            if isinstance(v, (int, float))
        ]
        if test_rollup
        else None
    )
    b_findings, blocked = budget_findings(ctx, test_file_durations=test_file_durations)
    d_findings = drift_findings(ctx, env_key=env_key)
    f_findings = flow_findings(ctx)
    t_findings = test_findings(
        ctx, test_rollup=test_rollup, file_sizes=file_sizes, selection_runs=selection_runs
    )
    flaky_rate, q_findings = flaky_section(ctx, repo)
    effect = path_effect.effect(ctx, env_key=env_key)
    return {
        "findings": b_findings + d_findings + f_findings + t_findings + q_findings,
        "blocked": blocked,
        "path_effect": effect,
        "flaky_rate": flaky_rate,
    }


__all__ = [
    "analyze",
    "budget_findings",
    "drift_findings",
    "flaky_section",
    "flow_findings",
    "test_findings",
]
