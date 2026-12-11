"""The known-red comparison of the standalone proof (`red_proof`): which failures a change may
leave red, and which tests a bug-fix item declares as its targets (Bb5f5792407).

Split out of `red_proof.py` (r-small-files); the names stay importable from there."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..config import Config
from ..core.globs import match as globs_match
from . import baseline_store as BS
from . import testselect as TS
from .red_proof_exec import FAILED


def _tolerated(
    failing: Sequence[str],
    ev: dict[str, Any],
    red: set[str],
    digests: Mapping[str, str],
    held_files: set[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(tolerated, held)`` of the failing ids (D-promiscuous-tolerate-main-red-2026-12-02): a
    failure does not hold when it is red on the target with the same failure text and is in
    none of ``held_files`` (the change's own tests and the ones that reach it). A record with
    no text, or a run with none, compares nothing and does not claim a new failure."""
    reasons = ev.get("failed_reasons") or {}
    ok: list[str] = []
    held: list[str] = []
    for i in failing:
        want, got = digests.get(i, ""), str(reasons.get(i, ""))
        same = i in red and bool(want) and bool(got) and BS.digest_of(got) == want
        reaches = i.split("::", 1)[0] in held_files
        (ok if same and not reaches else held).append(i)
    return tuple(ok), tuple(held)


def _accounted(
    said: dict[str, Any],
    ev: dict[str, Any],
    rows: set[tuple[str, str]],
    counts: dict[str, int],
    runner: Any,
) -> bool:
    """Whether the failure rows of a FAILED named run account for every failure it counted (a cut
    list, an unreadable count summary or a missing row proves nothing)."""
    named = counts.get(FAILED, 0) + counts.get("error", 0)
    return bool(
        runner.tests_failed(ev)
        and said["failing"]
        and not ev.get("failed_tests_more")
        and named > 0  # a run whose count summary cannot be read accounts for nothing
        and len(rows) >= named
    )


def _split_failures(
    failing: Sequence[str],
    ev: dict[str, Any],
    rows: set[tuple[str, str]],
    red: set[str],
    digests: Mapping[str, str],
    held_files: set[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(tolerated, held)``: `_tolerated`, and a test that both fails and errors is held (the
    target's record keeps one failure text per test, so a second row cannot be shown the same)."""
    tolerated, held = _tolerated(failing, ev, red, digests, held_files)
    twice = {i for i, _ in rows if sum(1 for j, _ in rows if j == i) > 1}
    return (
        tuple(i for i in tolerated if i not in twice),
        (*held, *(i for i in failing if i in twice and i not in held)),
    )


def _targets(tree: Path, globs: Sequence[str]) -> tuple[str, ...]:
    """The test files of ``tree`` that ``globs`` name: what a fix declares it makes pass."""
    listed = TS._listed(tree) or []
    return tuple(f for f in listed if TS.is_test_file(f) and any(globs_match(f, g) for g in globs))


def _held_files(chosen: Any, run: dict[str, Any]) -> tuple[str, ...]:
    """The test files a known red holds the change by: those it owns and reaches; for a bug-fix
    item (``run["targets"]`` set) only those it owns and declares, so that the other reds it
    reaches do not block the fix of one of them (Bb5f5792407)."""
    targets = run.get("targets")
    if targets is None:
        return (*chosen.own, *chosen.reach)
    return (*chosen.own, *targets)


def _declared(cfg: Config, st: Any, item: str) -> tuple[str, ...] | None:
    """The globs of ``item`` when it fixes a bug and `[merge].fix_known_red` tolerates the other
    known reds; None for any other item."""
    it = getattr(st, "items", {}).get(item)
    if cfg.merge.fix_known_red != "tolerate" or it is None or not getattr(it, "fixes", None):
        return None
    return tuple(getattr(it, "globs", None) or ())
