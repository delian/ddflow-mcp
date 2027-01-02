"""The guard tier: the cheap contract tests a selected ci runs for EVERY item (GM-guard-tier).

A selected run takes the tests a change reaches, and a change to a doc, a template, a golden or the
README can break a test that reads it without touching any file the selector knows. Each red main
of 2026-11-21/22 added one test to a hand-kept list afterwards. The tier is derived instead:

* the DECLARED guards: `[ci].always_tests` and any module with ``ALWAYS = True`` (`ci_scope`);
* the AUTOMATIC joiners: a test module that READS a generated or shared file (the README, docs,
  templates, goldens, fixtures; `testscope_reads`) or declares ``GOVERNS``, whose every test was
  measured at most `[ci].guard_test_max_s` (`durations`), cheapest first, while the tier fits
  `[ci].guard_budget_s` serial seconds. A module no run measured never joins.

* the SCANNERS (`ci.scans`): a test that globs a whole top directory and is in neither tier runs
  when a file it scans changed, whatever it costs and outside the tier's budget. One that declares
  ``SLOW_SCAN = "why"`` does not, and the evidence names it.

A declared module that alone costs more than the whole budget is left out with the message (the
slow tier); nothing is dropped silently: `left_out` carries every message, the evidence of the
run carries the counts and `ddflow ci run --list-guards` prints all of it.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from pathlib import Path

from ...config import Config
from ...core.bookkeeping import is_state
from .. import ci_scope as CS
from .. import durations as DU
from ..testscope import limits
from ..testselect import READS_CACHE, is_test_file
from . import failed_first as FF
from . import scans as SC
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
#: Left-out modules the evidence names; the count beside them is complete.
LEFT_OUT_SHOWN = 20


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
    #: guard -> how many of its samples were left out because the host was throttled
    throttled: dict[str, int] = field(default_factory=dict)
    #: samples set aside for better ones because no share was recorded with them
    unmarked: int = 0
    #: guards with throttled samples only: those count, and the cost may be too high
    only_throttled: list[str] = field(default_factory=list)
    #: guards with too few usable runs since the file landed, judged by those of all its versions
    older: list[str] = field(default_factory=list)
    #: the scanners the change woke, run beside the guards and charged to no budget
    scans: list[Guard] = field(default_factory=list)
    #: ``(path, why)`` of the scanners the change would have woken that do not run
    scans_left_out: list[tuple[str, str]] = field(default_factory=list)
    #: every scanner outside both tiers -> what it scans
    scanners: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def paths(self) -> list[str]:
        return [g.path for g in (*self.guards, *self.scans)]

    def evidence(self) -> dict:
        """The small recorded form: counts always complete, the left-out list bounded. The lists
        are there only when they name something."""
        ev: dict = {
            "guards": len(self.guards),
            "auto": sum(1 for g in self.guards if g.why.startswith("reads ")),
            "left_out": len(self.left_out),
            "unmeasured": len(self.unmeasured),
            "serial_s": round(self.serial_s, 1),
            "budget_s": self.budget_s,
        }
        if self.throttled:
            ev["throttled_left_out"] = sum(self.throttled.values())
        if self.unmarked:
            ev["unmarked_left_out"] = self.unmarked
        if self.only_throttled:
            ev["only_throttled"] = self.only_throttled[:LEFT_OUT_SHOWN]
        if self.older:
            ev["other_versions"] = len(self.older)
        if self.left_out:
            ev["left_out_tests"] = [list(entry) for entry in self.left_out[:LEFT_OUT_SHOWN]]
        if self.scans:
            ev["scans"] = [g.path for g in self.scans]
            ev["scans_s"] = round(sum(g.seconds or 0.0 for g in self.scans), 1)
            if fresh := [g.path for g in self.scans if g.seconds is None]:
                ev["scans_unmeasured"] = fresh  # their time is not in ``scans_s``
        if self.scans_left_out:
            ev["scans_left_out"] = [list(entry) for entry in self.scans_left_out]
        return ev


def _cut(cfg) -> float:
    return float(cfg.ci.guard_throttled_from)


def _cost(cfg, tree: Path, data: dict, path: str) -> DU.Cost:
    """The file's cost (no ``seconds`` when no run measured it): the median of the recorded runs,
    those since the file as it is in ``tree`` landed once they are enough, the throttled ones left
    out while there are others (`durations.cost`). Not the newest run (a loaded host inflates one) and not the least (that
    would hide a persistent slowdown): the median shrugs off a spike and still follows a real
    change."""
    row = (data.get("files") or {}).get(path)
    if row is None:
        return DU.Cost(None, DU.Usable([]))
    return DU.cost(row, DU.version_at(tree, path), _cut(cfg))


def _worst_test(data: dict, path: str, cut: float) -> float | None:
    """The slowest single test of ``path``, each by the median of its recorded runs (``None`` when
    none was measured)."""
    prefix = path.removesuffix(".py").replace("/", ".") + "."
    worst: float | None = None
    for key, row in (data.get("tests") or {}).items():
        if key.startswith(prefix) and (samples := DU.usable(row, cut).seconds):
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
        sec = _cost(cfg, tree, data, path).seconds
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
    cfg,
    tree: Path,
    data: dict,
    index: dict[str, READS.TestReads],
    taken: set[str],
    budget: int,
    spent: float,
) -> tuple[list[Guard], list[tuple[str, str]]]:
    cap = float(cfg.ci.guard_test_max_s)
    candidates: list[tuple[float, str, str]] = []
    out: list[tuple[str, str]] = []
    for path in sorted(set(index) - taken):
        why = _shared_read(index[path])
        sec, worst = _cost(cfg, tree, data, path).seconds, _worst_test(data, path, _cut(cfg))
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


def _index(tree: Path, repo: Path) -> dict[str, READS.TestReads]:
    """What each test file of ``tree`` reads. The cache is ``repo``'s: a ci run's tree is a scratch
    checkout with no local layer, and would parse every test again."""
    tests = sorted(
        p.relative_to(tree).as_posix()
        for p in (tree / "tests").rglob("*.py")
        if is_test_file(p.relative_to(tree).as_posix())
    )
    local = repo / READS_CACHE.parts[0] / READS_CACHE.parts[1]
    return READS.build(tree, tests, cache=repo / READS_CACHE if local.is_dir() else None)


def _scanning(cfg, tree: Path, data: dict, got: Tier, changed: list[str]) -> None:
    """Fill ``got`` with the scanners ``changed`` wakes: run, or left out with why."""
    on = limits(cfg)["reads"]
    paths = [c for c in changed if not is_state(c)]
    for path, patterns in got.scanners.items():
        hit = READS.scanned(patterns, paths)
        if not hit:
            continue
        if slow := SC.slow_reason(tree, path):
            got.scans_left_out.append((path, f"declares SLOW_SCAN: {slow} (scans {hit})"))
        elif not on:
            got.scans_left_out.append(
                (path, f"[gates].unit_tests_reads_index is off (scans {hit})")
            )
        else:
            got.scans.append(Guard(path, f"scans {hit}", _cost(cfg, tree, data, path).seconds))


def tier(
    cfg,
    tree: Path,
    *,
    repo: Path | None = None,
    tree_files: list[str] | None = None,
    changed: list[str] | None = None,
) -> Tier:
    """The guard tier of ``tree``: declared guards plus the cheap contract tests that joined,
    with what each cost (the durations store of ``repo``, default ``tree``) and what was left out.
    ``changed`` is the item's diff, which wakes the scanners; None (a listing) wakes none."""
    tree = Path(tree)
    home = Path(repo) if repo is not None else tree
    data = DU.load(home)
    index = _index(tree, home)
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
        auto, more = _automatic(cfg, tree, data, index, taken, budget, spent)
        out += more
    guards = [*declared, *auto]
    held = {g.path for g in guards} | set(whole)
    got = Tier(
        guards=guards,
        left_out=out,
        budget_s=budget,
        serial_s=sum(g.seconds or 0.0 for g in guards),
        measured=any(g.seconds is not None for g in guards),
        unmeasured=[g.path for g in guards if g.seconds is None],
        scanners=SC.scanners(tree, sorted(set(index) - held), index),
    )
    _note_samples(cfg, tree, data, got)
    _scanning(cfg, tree, data, got, changed or [])
    return got


def _note_samples(cfg, tree: Path, data: dict, got: Tier) -> None:
    """Which guards had samples left out as throttled, which have no others, and which were judged
    with the runs of all versions of the file."""
    for g in got.guards:
        cost = _cost(cfg, tree, data, g.path)
        said = cost.by
        if cost.older:
            got.older.append(g.path)
        got.unmarked += said.unmarked
        if said.only_throttled:
            got.only_throttled.append(g.path)
        elif said.left_out:
            got.throttled[g.path] = said.left_out


def _samples_said(got: Tier) -> list[str]:
    """Which measurements were set aside, and what stood in: nothing is left out unsaid."""
    lines = []
    if got.throttled:
        lines.append(
            f"{sum(got.throttled.values())} throttled sample(s) of {len(got.throttled)} guard(s) "
            "left out: the lanes were out of their CPU quota while they ran"
        )
    if got.unmarked:
        lines.append(
            f"{got.unmarked} older sample(s) left out: nothing says whether the host was throttled, "
            "and their guards have one from a run that was not"
        )
    if got.only_throttled:
        shown = got.only_throttled[:MOVE_SHOWN]
        more = " ..." if len(got.only_throttled) > len(shown) else ""
        lines.append(
            f"only throttled samples ({len(got.only_throttled)}), counted as they are: "
            f"{', '.join(shown)}{more}"
        )
    if got.older:
        shown = got.older[:MOVE_SHOWN]
        more = " ..." if len(got.older) > len(shown) else ""
        lines.append(
            f"{len(got.older)} guard(s) judged with the runs of all versions of the file, each with "
            f"fewer than {DU.ENOUGH_RUNS} usable runs since its file landed: "
            f"{', '.join(shown)}{more}"
        )
    return lines


def move_advice(got: Tier, *, timings: bool = True) -> str:
    """What to do when the declared tier alone is past its budget: the dearest modules first.
    ``timings=False`` is the text of a test failure: the same for the same modules whatever this
    run measured (the baseline comparator keys a failure by its text, and one carrying this run's
    seconds, or the modules ranked by them, made a red main read as a new offender on the next run,
    B-guard-tier-budget-1331), so it names neither: the budget alone."""
    if not timings:
        return (
            f"the declared guard tier is over [ci].guard_budget_s = {got.budget_s} s: move the "
            "dearest declared guards to the slow tier (drop `ALWAYS = True` or their "
            "[ci].always_tests glob); `ddflow ci run --list-guards` names them and their cost"
        )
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
    lines += _samples_said(got)
    if got.budget_s > 0 and got.serial_s > got.budget_s:
        lines.append(move_advice(got))
    if got.left_out:
        lines.append(f"left out ({len(got.left_out)}):")
        lines += [f"  {p}: {msg}" for p, msg in got.left_out]
    if got.scanners:
        lines.append(f"scanners ({len(got.scanners)}): each runs when a file it scans changed")
        lines += [f"  {p}: {', '.join(what)}" for p, what in sorted(got.scanners.items())]
    return lines


def also_in_ci(cfg: Config, repo: Path, tree: Path, sel, items) -> dict:
    """What a `ci run` of an ordinary change takes beside the selection `ddflow tests` shows, asked of
    the function that plans the run, so that the two say the same: the files that failed most often
    before in the gates of ``items``, how many of the reached ones the run keeps, how many files are
    above the bound, and the words. {} when it takes none."""
    entry = CS.tests_entry(tree)
    if sel.full or not sel.tests or not cfg.ci.failed_before or not entry or cfg.ci.command.strip():
        return {}
    guard_tier = tier(cfg, tree, repo=repo, changed=sel.changed)
    with FF.session(FF.Plan(before=lambda: FF.failed_most(items))):
        plan = CS.selection_plan(cfg, tree, entry, sel, guard_tier, TG.checks(cfg, tree, entry))
    if not plan.often:
        return {}
    files, extra = len(plan.tests), plan.often["files"]
    kept = files - extra
    text = f"`ddflow ci run` also takes {CS.often_said(cfg, files, extra)}"
    if kept < len(sel.tests):
        text += f"; of the tests the change reaches it runs the nearest {kept}"
    return {"tests": plan.tests[kept:], "kept": kept, **plan.often, "text": text}
