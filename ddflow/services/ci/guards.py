"""The guard tier: the cheap contract tests a selected ci runs for EVERY item (GM-guard-tier).

A selected run takes the tests a change reaches, and a change to a doc, a template, a golden or the
README can break a test that reads it without touching any file the selector knows. Each red main
of 2026-11-21/22 added one test to a hand-kept list afterwards. The tier is derived instead:

* the DECLARED guards: `[ci].always_tests` and any module with ``ALWAYS = True`` (`ci_scope`);
* the AUTOMATIC joiners: a test module that READS a generated or shared file (the README, docs,
  templates, goldens, fixtures; `testscope_reads`) or declares ``GOVERNS``, whose every test was
  measured at most `[ci].guard_test_max_s` (`durations`), cheapest first, while the tier fits
  `[ci].guard_budget_s` serial seconds. A module no run measured never joins.

A declared module that alone costs more than the whole budget is left out with the message (the
slow tier); nothing is dropped silently: `left_out` carries every message, the evidence of the
run carries the counts and `ddflow ci run --list-guards` prints all of it.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from pathlib import Path

from .. import ci_scope as CS
from .. import durations as DU
from ..testselect import READS_CACHE, is_test_file
from . import testscope_reads as READS
from . import tree_guards as TG

#: Repository paths whose content other files are generated from or pinned to: a test that reads
#: one of these is a contract test (a pin, a budget, a copy that must agree).
SHARED_PREFIXES = (
    "README.md",
    "docs/",
    "ddflow/templates/",
    "tests/golden/",
    "tests/data/",
    "tests/fixtures/",
    "tests/guard_baselines/",
    "tests/arch_baselines/",
)


#: Names a message lists before it says "...": the dearest modules, the first unmeasured ones.
MOVE_SHOWN = 5


@dataclass(frozen=True)
class Guard:
    path: str
    why: str
    seconds: float | None = None


@dataclass
class Tier:
    guards: list[Guard] = field(default_factory=list)
    #: ``(path, message)`` for every module a declaration or a budget left out.
    left_out: list[tuple[str, str]] = field(default_factory=list)
    budget_s: int = 0
    serial_s: float = 0.0
    measured: bool = False
    #: guards no run has measured: the budget cannot vouch for them (a missing time is not a zero)
    unmeasured: list[str] = field(default_factory=list)

    @property
    def paths(self) -> list[str]:
        return [g.path for g in self.guards]

    def evidence(self) -> dict:
        """The small recorded form: counts always complete, the lists bounded by the caller."""
        return {
            "guards": len(self.guards),
            "auto": sum(1 for g in self.guards if g.why.startswith("reads ")),
            "left_out": len(self.left_out),
            "unmeasured": len(self.unmeasured),
            "serial_s": round(self.serial_s, 1),
            "budget_s": self.budget_s,
        }


def _seconds(data: dict, path: str) -> float | None:
    """The file's cost: the median of its recorded runs (``None`` when no run measured it). Not the
    newest run (a loaded host inflates one) and not the least (that would hide a persistent
    slowdown): the median shrugs off a spike and still follows a real change."""
    row = (data.get("files") or {}).get(path)
    samples = row.get("s") if isinstance(row, dict) else None
    return statistics.median(samples) if samples else None


def _worst_test(data: dict, path: str) -> float | None:
    """The slowest single test of ``path``, each by the median of its recorded runs (``None`` when
    none was measured)."""
    prefix = path.removesuffix(".py").replace("/", ".") + "."
    worst: float | None = None
    for key, row in (data.get("tests") or {}).items():
        samples = row.get("s") if isinstance(row, dict) else None
        if key.startswith(prefix) and samples:
            worst = max(worst or 0.0, statistics.median(samples))
    return worst


def _why_declared(tree: Path, path: str) -> str:
    try:
        text = (tree / path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "matches [ci].always_tests"
    return (
        "declares ALWAYS = True"
        if CS.ALWAYS_DECLARATION.search(text)
        else "matches [ci].always_tests"
    )


def _shared_read(reads: READS.TestReads) -> str:
    """The first shared path ``reads`` names ("" for none)."""
    for path in (*reads.paths, *reads.literals, *reads.globs):
        if any(path == p or path.startswith(p) for p in SHARED_PREFIXES):
            return path
    return ""


def _declared(
    cfg, tree: Path, data: dict, budget: int, whole: set[str]
) -> tuple[list[Guard], list[tuple[str, str]]]:
    kept: list[Guard] = []
    out: list[tuple[str, str]] = []
    for path in CS.always_tests(cfg, tree):
        if path in whole:
            continue  # a tree guard has its own stage: not run twice, not charged to this budget
        sec = _seconds(data, path)
        if budget > 0 and sec is not None and sec > budget:
            out.append(
                (
                    path,
                    f"{sec:.0f} s on its own is over the tier budget "
                    f"([ci].guard_budget_s = {budget} s): slow tier",
                )
            )
        else:
            kept.append(Guard(path, _why_declared(tree, path), sec))
    return kept, out


def _automatic(
    cfg, tree: Path, data: dict, taken: set[str], budget: int, spent: float
) -> tuple[list[Guard], list[tuple[str, str]]]:
    cap = float(cfg.ci.guard_test_max_s)
    tests = sorted(
        p.relative_to(tree).as_posix()
        for p in (tree / "tests").rglob("*.py")
        if is_test_file(p.relative_to(tree).as_posix())
    )
    tests = [t for t in tests if t not in taken]
    local = tree / READS_CACHE.parts[0] / READS_CACHE.parts[1]
    index = READS.build(tree, tests, cache=tree / READS_CACHE if local.is_dir() else None)
    candidates: list[tuple[float, str, str]] = []
    out: list[tuple[str, str]] = []
    for path in tests:
        why = _shared_read(index[path])
        sec, worst = _seconds(data, path), _worst_test(data, path)
        if not why or sec is None or worst is None:
            continue  # reads nothing shared, or never measured: not a candidate
        if worst > cap:
            out.append(
                (
                    path,
                    f"a test takes {worst:.1f} s, over [ci].guard_test_max_s = {cap}: "
                    "it belongs to the slow tier",
                )
            )
        else:
            candidates.append((sec, path, why))
    kept: list[Guard] = []
    used = spent
    for sec, path, why in sorted(candidates):
        if used + sec > budget:
            out.append((path, f"over the tier budget ([ci].guard_budget_s = {budget} s)"))
        else:
            kept.append(Guard(path, f"reads {why}", sec))
            used += sec
    return kept, out


def tier(cfg, tree: Path, *, repo: Path | None = None, tree_files: list[str] | None = None) -> Tier:
    """The guard tier of ``tree``: declared guards plus the cheap contract tests that joined,
    with what each cost (the durations store of ``repo``, default ``tree``) and what was left out."""
    tree = Path(tree)
    data = DU.load(repo if repo is not None else tree)
    budget = int(cfg.ci.guard_budget_s)
    whole = TG.files(cfg, tree) if tree_files is None else tree_files
    declared, out = _declared(cfg, tree, data, budget, set(whole))
    spent = sum(g.seconds or 0.0 for g in declared)
    auto: list[Guard] = []
    if budget > 0 and spent >= budget:
        out.append(
            (
                "(automatic joiners)",
                f"the declared guards alone use the whole tier budget ({spent:.0f} of {budget} s)",
            )
        )
    elif budget > 0:
        # a tree guard runs in its own stage, outside this budget and the per-test cap
        taken = {g.path for g in declared} | {p for p, _ in out} | set(whole)
        auto, more = _automatic(cfg, tree, data, taken, budget, spent)
        out += more
    guards = [*declared, *auto]
    return Tier(
        guards=guards,
        left_out=out,
        budget_s=budget,
        serial_s=sum(g.seconds or 0.0 for g in guards),
        measured=any(g.seconds is not None for g in guards),
        unmeasured=[g.path for g in guards if g.seconds is None],
    )


def move_advice(got: Tier) -> str:
    """What to do when the declared tier alone is past its budget: the dearest modules first."""
    dear = sorted(
        (g for g in got.guards if g.seconds), key=lambda g: g.seconds or 0.0, reverse=True
    )[:MOVE_SHOWN]
    names = ", ".join(f"{g.path} ({g.seconds:.0f} s)" for g in dear)
    return (
        f"the guard tier costs {got.serial_s:.0f} serial s, over [ci].guard_budget_s = "
        f"{got.budget_s} s: move the dearest declared guards to the slow tier "
        f"(drop `ALWAYS = True` or their [ci].always_tests glob, and let the whole-suite runs "
        f"take them): {names}"
    )


def listing(got: Tier) -> list[str]:
    """The lines of `ddflow ci run --list-guards`."""
    lines = [
        f"guard tier: {len(got.guards)} test file(s), {got.serial_s:.0f} serial s of "
        f"{got.budget_s} s budget"
    ]
    for g in got.guards:
        sec = f"{g.seconds:7.1f} s" if g.seconds is not None else "  unmeasured"
        lines.append(f"  {sec}  {g.path}  ({g.why})")
    if got.unmeasured:
        shown = got.unmeasured[:MOVE_SHOWN]
        more = " ..." if len(got.unmeasured) > len(shown) else ""
        lines.append(
            f"unmeasured ({len(got.unmeasured)}): no run has timed these, so the budget cannot "
            f"vouch for them: {', '.join(shown)}{more}"
        )
    if got.budget_s > 0 and got.serial_s > got.budget_s:
        lines.append(move_advice(got))
    if got.left_out:
        lines.append(f"left out ({len(got.left_out)}):")
        lines += [f"  {p}: {msg}" for p, msg in got.left_out]
    return lines


def over_budget_message(got: Tier) -> str:
    """`move_advice` as a test's failure text: the same text for the same modules whatever this
    run measured. The baseline comparator keys a failure by its text, so one carrying this run's
    seconds made a red main read as a new offender on the next run (B-guard-tier-budget-1331);
    the dearest modules are named in alphabetical order, with no timing."""
    dear = sorted(
        (g for g in got.guards if g.seconds), key=lambda g: g.seconds or 0.0, reverse=True
    )[:MOVE_SHOWN]
    return (
        f"the declared guard tier is over [ci].guard_budget_s = {got.budget_s} s: move the "
        f"dearest declared guards to the slow tier (drop `ALWAYS = True` or their "
        f"[ci].always_tests glob; `ddflow ci run --list-guards` has the costs): "
        + ", ".join(sorted(g.path for g in dear))
    )
