"""Which tests an item's `ci run` takes (D-test-economy-r2): the affected ones, or the whole suite.

The default pre-push command is `pre-commit run --hook-stage pre-push`, run over the diff the
check is about (the branch against its base; `scope_to_diff` in `services.ci`), whose `tests`
hook runs the whole suite (about 12000 tests). For ONE item the run skips that hook
and runs the tests its change reaches instead -- the same selector the unit_tests gate and
`ddflow tests --item` use (`testselect`), with the same hub cut, budget and whole-suite
fallbacks. The whole suite stays for `--full`, the merge queue integrator (a batch) and every
change the selector cannot map. The scope is recorded as one marker line in the run's output,
from which the `ci` gate's evidence takes it (`ci_marker`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from ..adapters.env import DEFAULT as ENV
from ..config import Config
from ..core.bookkeeping import is_state
from ..core.globs import match as globs_match
from .ci import failed_first as FF
from .ci.tree_guards import digest
from .gates import deferred_outcome as DO
from .suite_judge import no_later_run
from .testscope import limits
from .testselect import changed_files, is_test_file, run_command, select

#: The hook ids a selected run skips; the selected tests replace them.
TESTS_HOOKS = "tests,scenarios"
#: Changes no import closure can reason about: the suite's own configuration.
INFRASTRUCTURE = frozenset(
    {"pyproject.toml", "uv.lock", ".pre-commit-config.yaml", ".importlinter", "pytest.ini"}
)
#: File types a change may have without the selector having to know them; anything else
#: (a lockfile, a script, a binary) runs the whole suite.
KNOWN_SUFFIXES = frozenset(
    {".py", ".md", ".txt", ".rst", ".toml", ".json", ".jsonl", ".yaml", ".yml", ".j2", ".jinja",
     ".ambr", ".sh", ".cfg", ".ini", ".csv"}
)  # fmt: skip
#: A test file that asks to run on every item's ci run, whatever the closure reaches.
ALWAYS_DECLARATION = re.compile(r"^ALWAYS\s*=\s*True\b", re.M)
#: Most paths the evidence lists, per list but the guards; the counts are always complete.
EVIDENCE_PATHS = 120


@dataclass
class Plan:
    scope: str  #: "selected" | "full" | "tree" (the whole-tree checks alone, `ddflow merge`)
    why: str
    command: str = ""  #: the pytest command for the selected tests ("" for full)
    skip: str = ""  #: the hook ids the main command skips
    tests: list[str] = field(default_factory=list)
    cut: list[str] = field(default_factory=list)
    cut_at: list[str] = field(default_factory=list)
    #: the always-run tests the selection did not already hold (`[ci].always_tests`)
    always: list[str] = field(default_factory=list)
    always_command: str = ""
    guard_tier: dict = field(default_factory=dict)  #: the tier's counts and cost (`ci.guards`)
    first_s: float = 0.0  #: what the first checks cost (`ci.static_preflight`), of the run's time
    always_s: float = 0.0  #: what they (and the tree guards) cost; set once they ran
    #: the whole-tree checks run after the tests (`ci.tree_guards.Check`), each its own stage
    tree_checks: list = field(default_factory=list)
    tree_digest: str = ""  #: which commands and files they were (`ci.tree_guards.digest`)
    #: which whole-tree checks a whole-suite run holds itself (their digest), "" for none or unknown
    holds: str = ""
    tree_tests: int | None = None  #: the tests they ran; None when the runner gave no count
    ok: dict[str, bool] = field(default_factory=dict)  #: stage ("selected"|"always") -> passed
    #: whether it took the suite slot and on what (`ci.admission.decide`)
    admission: dict = field(default_factory=dict)
    #: The whole suite is left to the scheduled deferred run (`[ci].full_suite_interval_s`): this
    #: plan runs the guards and the tests it can name, and the gate records PARTIAL.
    deferred: bool = False
    #: every test file the change reaches: run in the selection, by a guard, or cut
    reached: int = 0
    #: why no test was chosen for this change (only what runs on every change does); "" when one was
    unchosen: str = ""
    #: why the tests of this run are a choice among many more (`ci.failed_first`); "" when they are not
    narrowed: str = ""
    #: the reached tests over the budget that a whole-tree check of this run takes anyway
    guarded: list[str] = field(default_factory=list)
    #: the files taken because they failed most often before, and how many of the run's files are
    #: above the budget through them: {} when there are none
    often: dict = field(default_factory=dict)
    #: the files of failed tests no run has judged since (`_with_owed`): {} when there are none
    owed: dict = field(default_factory=dict)

    def commands(self) -> list[str]:
        """The pytest commands of a selected run, in order (the selection, then the guards)."""
        return [c for c in (self.command, self.always_command) if c]

    def evidence(self, sha: str = "") -> dict:
        """The recorded form: small, and complete in its counts."""
        ev: dict = {"scope": self.scope, "why": self.why, "sha": sha}
        if self.scope == "selected":
            ev.update(
                reached=self.reached or len(self.tests) + len(self.cut),
                selected=len(self.tests),
                tests=self.tests[:EVIDENCE_PATHS],
                cut=len(self.cut),
                cut_tests=self.cut[:EVIDENCE_PATHS],
                guarded_tests=self.guarded[:EVIDENCE_PATHS],
                cut_at_hubs=self.cut_at[:EVIDENCE_PATHS],
                always=len(self.always),
                always_tests=list(self.always),  # whole: unit_tests takes a missing one as not run
                always_s=round(self.always_s, 1),
                guard_tier=self.guard_tier,
            )
            if self.deferred:
                ev["deferred"] = True
            if self.unchosen:
                ev["unchosen"] = self.unchosen
            if self.often:
                ev["failed_before"] = self.often
            if self.narrowed:
                ev["narrowed"] = self.narrowed
        if self.owed:
            ev["after_failure"] = self.owed
        if self.first_s:
            ev["preflight_s"] = round(self.first_s, 1)
        if self.holds:
            ev["holds"] = self.holds
        if self.tree_checks:
            ev["tree_guards"] = {
                "checks": [c.id for c in self.tree_checks],
                "files": sum(len(c.files) for c in self.tree_checks),
                "tests": self.tree_tests,
                "digest": self.tree_digest,
            }
        return ev


def tests_entry(root: Path, hook_id: str = "tests") -> str:
    """The `entry:` of the pre-commit hook ``hook_id`` ("" when the config has none or it is
    not a plain or folded scalar). No YAML parser: the entry is a scalar on the lines after
    `entry:` up to the next key."""
    try:
        lines = (Path(root) / ".pre-commit-config.yaml").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    at = next((i for i, ln in enumerate(lines) if re.match(rf"\s*-\s*id:\s*{hook_id}\s*$", ln)), -1)
    if at < 0:
        return ""
    for i in range(at + 1, len(lines)):
        if re.match(r"\s*-\s*id:", lines[i]):
            break
        m = re.match(r"(\s*)entry:\s*(.*)$", lines[i])
        if not m:
            continue
        indent, first = len(m[1]), m[2].strip()
        if first and first not in (">", ">-", "|", "|-"):
            return first.strip("\"'")
        parts: list[str] = []
        for body in lines[i + 1 :]:
            if body.strip() and len(body) - len(body.lstrip()) <= indent:
                break
            parts.append(body.strip())
        return " ".join(p for p in parts if p)
    return ""


def always_tests(cfg: Config, tree: Path) -> list[str]:
    """The test files that run for every item whatever the change reaches: those matching
    `[ci].always_tests` and those declaring `ALWAYS = True`. They are the repo-wide guards and
    pins, whose input is the whole code base, so no import closure can know a change affects
    them (a new constant, a new knob in a pinned output)."""
    tests = Path(tree) / "tests"
    if not tests.is_dir():
        return []
    globs = list(cfg.ci.always_tests)
    found: list[str] = []
    for f in sorted(tests.rglob("*.py")):
        rel = f.relative_to(tree).as_posix()
        if not is_test_file(rel):
            continue
        if any(globs_match(rel, g) for g in globs):
            found.append(rel)
            continue
        try:
            if ALWAYS_DECLARATION.search(f.read_text(encoding="utf-8", errors="replace")):
                found.append(rel)
        except OSError:
            continue
    return found


def _with_tree_checks(scope: Plan, checks, entry: str, tree: Path) -> Plan:
    """``scope`` with the whole-tree ``checks`` after its tests. A guard file they hold leaves the
    always-run stage, so it runs once."""
    held = {f for c in checks for f in c.files}
    rest = [t for t in scope.always if t not in held]
    if len(rest) != len(scope.always):
        scope.always = rest
        scope.always_command = run_command(entry, rest, tree) if rest else ""
    scope.tree_checks = list(checks)
    scope.tree_digest = digest(scope.tree_checks) if checks else ""
    if checks:
        scope.why += f", {len(checks)} whole-tree check(s)"
    return scope


def _owed_here(owed: Iterable[str], tree: Path, base: str) -> tuple[list[str], list[str]]:
    """(the files of ``owed`` to run in ``tree``, those that are gone). One that is gone cannot
    fail; it may have been renamed, so then the test files the change holds are to run too."""
    there = [f for f in owed if (tree / f).is_file()]
    gone = [f for f in owed if f not in there]
    changed = (changed_files(tree, base) or []) if gone else []
    new = [c for c in changed if is_test_file(c) and (tree / c).is_file()]
    return list(dict.fromkeys([*there, *new])), gone


def _with_owed(scope: Plan, tree: Path, base: str, entry: str) -> Plan:
    """``scope`` with every file of `FF.owed_files`, the failed tests no run has judged since: before
    any budget, so a rerun answers for them (B-partial-after-failure-skips-failed-tests). A file
    that a guard or a runnable whole-tree check of this run takes is not added again. What the run
    still cannot take is named (`left_out`): then it clears no failure."""
    owed = FF.owed_files()
    if not owed or scope.scope != "selected":
        return scope
    here, gone = _owed_here(owed, tree, base)
    checked = {f for c in scope.tree_checks if c.command and not c.problem for f in c.files}
    more = [f for f in here if f not in {*scope.tests, *scope.always, *checked}]
    if more and (cmd := run_command(entry, [*more, *scope.tests], tree)):
        scope.tests, scope.command = [*more, *scope.tests], cmd
        scope.cut = [t for t in scope.cut if t not in more]
        scope.why += f", {len(more)} file(s) that hold an earlier failed test"
        more = []
    scope.owed = {"files": len(owed), "gone": gone[:EVIDENCE_PATHS], "left_out": more}
    return scope


def _infrastructure(changed: list[str]) -> str:
    """Why a change is beyond the selector (the suite's configuration, an unknown file type)."""
    for c in changed:
        if is_state(c):
            continue
        name = c.rsplit("/", 1)[-1]
        if name == "conftest.py" or (
            c.startswith("tests/") and name.endswith(".py") and not is_test_file(c)
        ):
            return f"{c} is test infrastructure"
        if c in INFRASTRUCTURE or name in INFRASTRUCTURE:
            return f"{c} configures the suite"
        suffix = "." + name.rsplit(".", 1)[-1] if "." in name else ""
        if suffix not in KNOWN_SUFFIXES:
            return f"{c} is a file type the selector does not know"
    return ""


def _guarded(tree_checks) -> bool:
    """Whether the whole-tree ``tree_checks`` run tests: a verdict without any other guard."""
    return any(c.tests for c in tree_checks)


def _no_test_reaches(entry: str, tree: Path, always: list[str], tier=None, tree_checks=()) -> Plan:
    """The plan for a change no test reaches (a config-only change). The whole-suite hook is
    skipped by pre-commit for a diff that matches no test file, so running it proves nothing and
    the gate would be unavailable (B-ci-unavailable-config-only-change): the always-run guards run
    instead, a real verdict. With none declared, the whole suite stays."""
    why = "no test reaches the change (running none would pass vacuously)"
    cmd = run_command(entry, always, tree) if always else ""
    if not cmd and not _guarded(tree_checks):
        return Plan("full", why)
    return Plan(
        "selected",
        f"{why}: {len(always)} always-run guard file(s) run",
        "",
        TESTS_HOOKS,
        [],
        [],
        [],
        always,
        cmd,
        guard_tier=tier.evidence() if tier is not None else {},
    )


def _hub_part(
    cfg: Config, tree: Path, entry: str, sel, runs_anyway: set[str]
) -> tuple[list[str], str, list[str], int]:
    """What a change of which only the whole suite would say enough runs of the files ``sel`` found:
    (the tests `failed_first.choose` takes, their command, the reached files left out, how many it
    reaches). No tests when there are none or the command cannot be narrowed.
    Ports and adapters: no new one. git is read through `adapters.git` in `FF.added_lately`; the
    gate records come from the state that the api layer loaded (`FF.Plan.before`)."""
    if sel is None:
        return [], "", [], 0
    most = cfg.gates.unit_tests_max_files
    chosen = FF.choose(sel, FF.failed_before(), FF.added_lately(tree, most or 1), most, runs_anyway)
    cmd = run_command(entry, chosen, tree) if chosen else ""
    ran = {*runs_anyway, *(chosen if cmd else ())}
    reached = [t.path for t in (*sel.tests, *sel.cut)]
    return chosen if cmd else [], cmd, [t for t in reached if t not in ran], len(reached)


def _deferred_or_full(
    cfg: Config, tree: Path, entry: str, why: str, tier=None, tree_checks=(), sel=None
) -> Plan:
    """The plan for a change only the whole suite keeps recall for (infrastructure, suite
    configuration, an unknown file type, a hub): the whole suite while there is no deferral, else
    the guards run now and the suite is left to the scheduled run (`services.deferred`). Never
    deferred without a guard to run in its place (a gate that ran nothing proves nothing). What
    ``sel`` found is too much to run: `failed_first.choose` chooses, and the rest is counted as left out."""
    full = Plan("full", f"{why}: only the whole suite keeps recall")
    if blocked := no_later_run(cfg, tree):
        return Plan("full", f"{full.why} (no scheduled run would take it: {blocked})")
    guards = tier.paths if tier is not None else always_tests(cfg, tree)
    cmd = run_command(entry, guards, tree) if guards else ""
    if not cmd and not _guarded(tree_checks):
        return full
    run = {*guards, *(f for c in tree_checks if c.command and not c.problem for f in c.files)}
    chosen, tests_cmd, left, reached = _hub_part(cfg, tree, entry, sel, run)
    return Plan(
        "selected",
        f"{why}: the whole suite is deferred to the scheduled run, {len(guards)} always-run "
        f"guard file(s) run now, {reached} test file(s) reached: {len(chosen) or 'none'} chosen, "
        f"{len(left)} not run",
        tests_cmd,
        TESTS_HOOKS,
        chosen,
        left,
        [],
        list(guards),
        cmd,
        guard_tier=tier.evidence() if tier is not None else {},
        deferred=True,
        reached=reached,
        unchosen="" if chosen else why,
        narrowed=why if chosen else "",
    )


def plan(cfg: Config, tree: Path, base: str, *, requested: str, tier=None, tree_checks=()) -> Plan:
    """The scope of one item's run in ``tree`` (HEAD merged with ``base``): ``requested`` is
    "selected" or "full" (the knob, or `--full`). Every refusal to select says why. A selected
    run ends with the whole-tree ``tree_checks`` (`ci.tree_guards.checks`); a whole-suite run
    with those the suite does not hold (a command of the project's own)."""
    scope = _scoped(cfg, tree, base, requested, tier, tree_checks)
    if scope.scope != "selected":
        held = [c for c in tree_checks if c.held]
        # the project's own command may be anything, and a check that cannot be built is held by
        # nothing: then they all run after the suite
        # pre-commit skips the hooks the environment's SKIP names: then the suite may hold no lint
        skips = ENV.get("SKIP", "").strip()
        # only a whole suite asked for runs its hooks over every file; one a selection escalated
        # to still runs them over the diff (`runner._default_on_the_diff`)
        whole = requested == "full" and not cfg.ci.command.strip() and not skips
        if held and whole and not any(c.problem for c in held):
            scope.holds = digest(held)
            tree_checks = [c for c in tree_checks if not c.held]
    entry = tests_entry(tree)
    scope = _with_tree_checks(scope, tree_checks, entry, tree)
    return _with_owed(scope, tree, base, entry)


def _scoped(cfg: Config, tree: Path, base: str, requested: str, tier, tree_checks) -> Plan:
    if requested != "selected":
        return Plan("full", "the whole suite was asked for ([ci].tests_scope or --full)")
    if cfg.ci.command.strip():
        return Plan("full", "an explicit [ci].command runs as written")
    entry = tests_entry(tree)
    if not entry:
        return Plan("full", "the pre-commit config has no `tests` hook to replace")
    changed = changed_files(tree, base)
    if changed is None:
        return Plan("full", f"git could not say what changed since {base}")
    sel = select(tree, base, changed=changed, **limits(cfg))
    if why := _infrastructure(changed):
        return _deferred_or_full(cfg, tree, entry, why, tier, tree_checks, sel)
    if sel is None:
        return Plan("full", f"git could not say what changed since {base}")
    if sel.full:
        return _deferred_or_full(cfg, tree, entry, sel.full, tier, tree_checks, sel)
    return _selection_plan(cfg, tree, entry, sel, tier, tree_checks)


def _left_out(sel, paths: list[str], always: list[str], tree_checks) -> tuple[list[str], list[str]]:
    """The reached tests beside the chosen ``paths`` that NO stage of this run takes, and those a
    runnable whole-tree check takes anyway (it keeps a file the always-run guards name too): one a
    guard stage runs is not left out."""
    checked = {f for c in tree_checks if c.command and not c.problem for f in c.files}
    over = [t.path for t in (*sel.cut, *sel.tests) if t.path not in paths]
    return [t for t in over if t not in checked and t not in always], [
        t for t in over if t in checked
    ]


def _beside(cfg: Config, tree: Path, sel, failed: list[str], runs_anyway: set[str], over: bool):
    """`failed_first.beside` under the project's settings; git is asked only when places are to fill."""
    places = cfg.ci.failed_before
    lately = FF.added_lately(tree, 5 * places) if places and failed else []
    most = cfg.gates.unit_tests_max_files
    return FF.beside(sel, failed, lately, most, places, runs_anyway, over)


def over_budget(cfg: Config, files: int) -> int:
    """How many of the ``files`` a run takes are above `[gates].unit_tests_max_files`."""
    most = cfg.gates.unit_tests_max_files
    return max(0, files - most) if most else 0


def often_said(cfg: Config, files: int, often: int) -> str:
    """What is said of the ``often`` files that are among the ``files`` of a run."""
    above = over_budget(cfg, files)
    bound = f"[gates].unit_tests_max_files = {cfg.gates.unit_tests_max_files}"
    return (
        f"{often} test file(s) that failed most often before ([ci].failed_before = "
        f"{cfg.ci.failed_before})" + (f", {above} file(s) above {bound}" if above else "")
    )


def also_in_ci(cfg: Config, tree: Path, sel, failed: list[str]) -> dict:
    """What a `ci run` takes beside the selection ``sel`` that `ddflow tests` shows: the files, how
    many reached ones it keeps, and the words. {} when it takes none."""
    if sel.full or not sel.tests:
        return {}
    paths, often = _beside(cfg, tree, sel, failed, set(always_tests(cfg, tree)), bool(sel.cut))
    if not often:
        return {}
    files = len(paths) + len(often)
    text = f"`ddflow ci run` also takes {often_said(cfg, files, len(often))}"
    if len(paths) < len(sel.tests):
        text += f"; over the bound it keeps the nearest {len(paths)} of these"
    return {
        "tests": often,
        "kept": len(paths),
        "over_budget": over_budget(cfg, files),
        "text": text,
    }


def _selection_plan(cfg: Config, tree: Path, entry: str, sel, tier, tree_checks) -> Plan:
    """The plan that runs what ``sel`` holds, and beside it what failed most often before
    (`failed_first.beside`). One that cut reached tests is deferred (its pass is partial), or the
    whole suite when no scheduled run would take the cut ones."""
    paths = [t.path for t in sel.tests]
    guards = tier.paths if tier is not None else always_tests(cfg, tree)  # `ci.guards.tier`
    if not paths:
        return _no_test_reaches(entry, tree, list(guards), tier, tree_checks)
    cut, _ = _left_out(sel, paths, guards, tree_checks)
    reached = len(paths) + len(sel.cut)
    blocked = no_later_run(cfg, tree) if cut else ""
    if blocked:
        # no scheduled run to owe the cut tests to: a selection that leaves reached tests out
        # proves nothing about them, so it is no selection (B8f8795491f)
        return Plan(
            "full",
            f"{len(cut)} of {reached} reached test file(s) are over the budget "
            "([gates].unit_tests_max_files) and no scheduled run would take them "
            f"({blocked}): only the whole suite keeps recall",
        )
    checked = {f for c in tree_checks if c.command and not c.problem for f in c.files}
    paths, often = _beside(cfg, tree, sel, FF.failed_before(), {*guards, *checked}, bool(cut))
    tests = [*paths, *often]  # what it reaches first: the record lists only so many
    always = [t for t in guards if t not in tests]
    cmd = run_command(entry, tests, tree)
    always_cmd = run_command(entry, always, tree) if always else ""
    if not cmd:
        return Plan("full", "the `tests` hook cannot narrow its tests safely")
    cut, guarded = _left_out(sel, tests, always, tree_checks)
    why = f"{len(paths)} test file(s) its change reaches"
    if cut:
        why = DO.cut_counts(reached, reached - len(cut), len(cut)) + " at the budget"
    if sel.neutral:
        why += " (the change is whitespace/comment-only: behaviour-neutral)"
    if often:
        why += f", {often_said(cfg, len(tests), len(often))}"
    if always:
        why += f", {len(always)} always-run guard file(s)"
    return Plan(
        "selected", why, cmd, TESTS_HOOKS, tests, cut, sel.cut_at, always, always_cmd,
        guard_tier=tier.evidence() if tier is not None else {},
        deferred=bool(cut),  # its pass is partial: the cut tests await the scheduled run
        reached=reached, guarded=guarded,
        often={"files": len(often), "over_budget": over_budget(cfg, len(tests))} if often else {},
    )  # fmt: skip
