"""B16 — the tests a change reaches, derived from the diff rather than guessed.

"Choosing which tests to run by reasoning about the change is guessing — derive it."
This is the fast-feedback half: while an agent works, it runs the tests its diff can
reach, in parallel, after each change. The other half is the WHOLE suite, because a
targeted sweep hides standing breakage (on the source project a full run found 12
pre-existing failures that every targeted run had missed). Where that whole run happens
is `unit_tests_scope`'s answer (D-gate-economy 1): once the item's ci gate has PASSED the
whole suite on the clean commit its tree holds now, the unit_tests gate of a bug fix or a small
task runs the selection; in every other case -- no passing ci on this tree, a larger
task, a selection that cannot be made -- the unit_tests gate runs the whole suite itself,
except that a ci gate whose SELECTED run passed on this tree is the evidence: the gate is
covered by it and never starts the whole suite (B9ec96cb844).

A test is selected when, relative to the item's base:

* it is itself a changed test file;
* a changed ``conftest.py`` sits in its directory or above it (pytest applies it there
  without any import);
* it imports a changed module, directly or through ONE module that does — read from
  the Python import graph of the repository, not from names (`testreach`: the walk is cut
  at a hub, a module that `[gates].unit_tests_hub_importers` or more files import);
* its file name carries a changed file's stem (``test_gates.py`` for ``gates.py``) — the
  convention that covers languages this module does not parse;
* it DECLARES it governs the changed path: a test of repo-wide structure (architecture
  guards, a package layout, packaging) imports nothing it checks, so it says what it
  checks with a module-level ``GOVERNS = ("ddflow/api/**", ...)`` of globs, and a change
  to a path matching one selects it (B2a1eaa259e);
* it LISTS a package a module was added to or removed from (`testidents.listing_tests`): a
  layout test that walks the package from disk spells its name in quotes, and imports
  nothing the new module could change;
* it names a changed DATA file -- a fixture, a golden file, a baseline -- that lives below
  a directory holding tests, or inside a package (a template): a test reads one by its path,
  never by an import (`_data_readers` says how it is matched).

What it misses, stated so nobody mistakes it for the suite -- the whole run catches these:

* a test that only drives the program in a SUBPROCESS (`python -m pkg ...`) imports
  nothing it exercises;
* a test more than `[gates].unit_tests_max_hops` imports away from the change (it imports C, C imports B,
  B imports the changed A);
* a test that reaches the change only through a re-exporting package ``__init__``;
* a package name built at run time, for the listing rule;
* a test that builds a changed data file's path at run time, when another test spells
  the file's name together with its directory: only that most specific match is taken.

A selection is also bounded: past `[gates].unit_tests_max_files` the farthest tests are
cut (changed tests, then declared ones, then direct importers, then two-hop ones) and the
cut set is reported with the selection. A pick only a text guess backs -- a name word shared
with a changed file (`gate.py` is a word of 94 test names), a phrase the test says -- sorts
after the direct importers of a changed module (a graph fact), and a name that leads with the
word (`test_mcp_*` for `mcp.py`) before one that holds it in the middle. A changed hub or
test infrastructure selects nothing short of the whole suite (`Selection.full`).

The two import bounds are chosen: unbounded, the layer that imports everything (a CLI,
an MCP registry) made one leaf module "reach" 42 of 87 test files on this repository.
Precision for fast feedback, recall at the gate.

And what it over-selects, by choice: when no test spells a changed data file's name with
one of its directories, every test that spells the bare name or the nearest directory is
taken -- the reader that gets the directory from a constant (`FIXTURES / "corpus.jsonl"`),
and also a test that only writes a `corpus.jsonl` of its own or reads another file in
`fixtures/`. Text cannot tell them apart; a missed reader hides breakage until the gate,
an extra test costs seconds. Taking every spelling always would cost more than it saves:
a nearest directory like `dedupe` is also a gate name in 22 tests here.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ..core import globs
from ..infra import git as GIT
from . import changes as CH
from . import testidents as TI
from . import testreach as TR
from . import testrunner as TRN
from .ci import named_reads as NR
from .ci import testscope_reads as READS
from .testrunner import pyproject as PP
from .testrunner import pytest_runner as PT
from .testrunner.shell import single_invocation
from .testrunner.testfiles import is_test_file

#: The reads index's cache, in the checkout's git-ignored local layer.
READS_CACHE = Path(".ddflow") / "local" / "cache" / "test-reads.json"

#: A stem this short (`db`, `io`) is inside too many test names to mean anything.
_MIN_STEM = 3


def _signature(source: str) -> str | None:
    """The whole module AST with positions stripped: comments, blank lines and whitespace are
    already gone, so two sources share a signature exactly when they differ ONLY in those — a
    format/comment change pytest's runtime cannot observe. Import statements are part of the
    body like any other: reordering two imports is a DIFFERENT signature, because Python runs
    them in order and an import's side effect (a star import, a registration, a circular
    import) is observable (roborev finding on bug B0bdd3b9a39). ``None`` when the source
    cannot be parsed ("neutral" is never claimed on a parse failure: what could not be read
    stays uncharted)."""
    try:
        mod = ast.parse(source)
    except (SyntaxError, ValueError, TypeError):
        return None
    return ast.dump(mod, include_attributes=False)


def behaviour_neutral(tree: Path, base: str, changed: list[str]) -> bool:
    """Whether every changed ``.py`` file differs from ``base`` only in whitespace or comments
    (a format/comment-only fix). No test can fail on such a change, so the whole-suite fallback
    for a changed hub is needless (bug B0bdd3b9a39). An import REORDER is not neutral: imports
    are run in order and their side effects are observable. Non-Python changes are not judged —
    they are not what puts a hub on the whole-suite path."""
    py = [c for c in changed if c.endswith(".py")]
    if not py:
        return False
    for path in py:
        base_blob = GIT.run(tree, "show", f"{base}:{path}")
        ours = TR.read_text_or_empty(tree / path)
        if not base_blob.ok or not ours:
            return False
        ours_sig = _signature(ours)
        base_sig = _signature(base_blob.out)
        if not ours_sig or not base_sig or ours_sig != base_sig:
            return False
    return True


def _hub_answer(
    tree: Path, base: str, changed: list[str], hubs: dict, prior_full: str
) -> tuple[bool, str]:
    """(neutral, whole-suite reason) for a changed hub: True when the change is
    whitespace/comment-only so no test observes it, else the reason running only the importers
    would lose recall."""
    touched = TR.hubs_touched(changed, hubs)
    if not touched:
        return False, prior_full
    if behaviour_neutral(tree, base, changed):
        return True, prior_full
    return False, prior_full or f"a hub module changed: {', '.join(touched)}"


def _named(stem: str, test_name: str) -> bool:
    """``stem`` as a whole word of ``test_name`` (a plural allowed): `cli` names
    `test_cli_parity` and not `test_client`."""
    return bool(re.search(rf"(?:^|[_.-]){re.escape(stem)}s?(?:$|[_.-])", test_name))


#: How near a test is to the change, nearest first; the budget cuts from the far end. A test that
#: only READS a changed file (`RANK_READS`) is the farthest: a README edit must not push out the
#: importers of the code that changed beside it.
RANK_CHANGED, RANK_DECLARED, RANK_DIRECT, RANK_TWO_HOP, RANK_READS = 0, 1, 2, 3, 4


@dataclass(frozen=True)
class Selected:
    path: str
    reason: str
    rank: int = RANK_DECLARED


@dataclass
class Selection:
    base: str
    changed: list[str] = field(default_factory=list)
    tests: list[Selected] = field(default_factory=list)
    unparsed: list[str] = field(default_factory=list)  #: .py files the graph could not read
    cut: list[Selected] = field(default_factory=list)  #: over the budget, not selected
    known: list[str] = field(default_factory=list)  #: every test file of the tree
    near: list[str] = field(default_factory=list)  #: what the change reaches, nearest first
    #: Tests a route that reaches the change picked (changed, under a changed conftest, an
    #: importer, a data reader, declared, a reader of the path): a test only a name, a spelled
    #: identifier, a listing or a shared phrase picked is not here.
    backed: set[str] = field(default_factory=set)
    cut_at: list[str] = field(default_factory=list)  #: hubs the import walk did not pass
    full: str = ""  #: why only the whole suite is safe (a hub or test infrastructure changed)
    #: Every changed ``.py`` file differs from its base only by import ordering, whitespace
    #: or comments: no test's outcome can change, so the whole-suite fallback is needless
    #: (a lint fix to a hub, bug B0bdd3b9a39).
    neutral: bool = False


def changed_files(tree: Path, base: str) -> list[str] | None:
    """Every path that differs from ``base``: committed on the branch, staged, unstaged
    and untracked. None when git cannot answer — never an empty "nothing changed"."""
    # A rename is its OLD path too (`changed_paths` default): the old module's importers
    # are the ones a rename breaks.
    return CH.changed_paths(tree, base, include=("committed", "tracked", "untracked"))


def _listed(tree: Path) -> list[str] | None:
    """Every tracked and untracked (not ignored) path."""
    paths = GIT.files(tree, "all")
    return None if paths is None else sorted(set(paths))


_NAMED_AFTER = "named after "
_GUESSES = (_NAMED_AFTER, "says ")  #: reasons that are a text match, not a route
_GUESS_LED, _GUESS_MIDDLE = 0.25, 0.5  #: where a guess sorts past the direct importers


class _Picks:
    """Test -> (why, rank); the first reason stays, the nearest rank wins. ``backed`` is the
    tests some route OTHER than a text guess (`_GUESSES`) picked, ``led`` the tests whose name
    BEGINS with the shared word (`test_mcp_resources` for `mcp.py`: the file is its subject).
    The budget cuts in `tier` order: a guess is kept after the direct importers of a changed
    module, a led name before one holding the word in the middle, all before the two-hop ones."""

    def __init__(self) -> None:
        self.by: dict[str, tuple[str, int]] = {}
        self.backed: set[str] = set()
        #: Tests a route that reaches the change picked: a changed test, one under a changed
        #: conftest, an importer, a data reader or a declared one, a reader of the changed path.
        #: Not a spelled identifier, a listed name, a shared phrase or a name guess.
        self.routed: set[str] = set()
        self.led: set[str] = set()
        #: Tests that declare (`GOVERNS`) they check a changed path: never cut (B50a14f2239).
        self.governors: set[str] = set()
        self.reach: Counter[str] = (
            Counter()
        )  #: changed names a test spells; a tie-break: a spelled name beats a directory-only guess

    def tier(self, test: str) -> float:
        """The cut order of a pick: its rank, but a declared pick only a text guess backs sorts
        past the direct importers (`RANK_DIRECT`), led names first."""
        rank = self.by[test][1]
        if test in self.backed or rank != RANK_DECLARED:
            return rank
        return RANK_DIRECT + (_GUESS_LED if test in self.led else _GUESS_MIDDLE)

    def __call__(self, test: str, why: str, rank: int) -> None:
        if not why.startswith(_GUESSES):
            self.backed.add(test)
        if test not in self.by:
            self.by[test] = (why, rank)
        elif rank < self.by[test][1]:
            self.by[test] = (self.by[test][0], rank)

    def many(self, found: dict[str, str], rank: int, routed: bool = False) -> None:
        for t, why in found.items():
            self(t, why, rank)
            if routed:
                self.routed.add(t)

    def route(self, test: str, why: str, rank: int) -> None:
        """`__call__` for a route that reaches the change."""
        self(test, why, rank)
        self.routed.add(test)


def _by_name(
    changed: list[str], tests: list[str], pick: _Picks, where: tuple[str, ...] = ()
) -> None:
    stems = {PurePosixPath(c).stem for c in changed if not is_test_file(c, where)}
    stems -= {"__init__", "conftest"}
    for t in tests:
        name = PurePosixPath(t).stem
        hits = [s for s in sorted(stems) if len(s) >= _MIN_STEM and _named(s, name)]
        if hits:
            pick(t, f"{_NAMED_AFTER}{hits[0]}", RANK_DECLARED)
            pick.reach[t] += len(hits)  # a name holding two changed stems is nearer than one
            lead = name.removeprefix("test_")
            if any(
                len(s) >= _MIN_STEM and re.match(rf"{re.escape(s)}s?(?:$|[_.-])", lead)
                for s in stems
            ):
                pick.led.add(t)


def _changed_code(
    tree: Path, changed: list[str], where: tuple[str, ...], pick: _Picks
) -> list[str]:
    """Pick the changed tests that are still there; the changed files that are no test."""
    code = [c for c in changed if not is_test_file(c, where)]
    for c in changed:
        if c not in code and (tree / c).exists():
            pick.route(c, "changed", RANK_CHANGED)
    return code


def _by_conftest(changed: list[str], tests: list[str], pick: _Picks, budget: int) -> str:
    """Pick every test under a changed conftest; the reason the whole suite is the only
    safe answer when that is more than the budget, else ""."""
    full = ""
    for c in changed:
        if PurePosixPath(c).name != "conftest.py":
            continue
        scope = str(PurePosixPath(c).parent)
        under = [t for t in tests if scope in (".", "") or t.startswith(scope + "/")]
        for t in under:
            pick.route(t, f"under changed {c}", RANK_CHANGED)
        if 0 < budget < len(under):
            full = f"{c} is test infrastructure for {len(under)} tests (budget {budget})"
    return full


def _bounded(sel: Selection, picks: _Picks, max_files: int) -> None:
    """Fill ``sel.tests`` from the picks, nearest first (`_Picks.tier`); the farthest past
    ``max_files`` go to ``sel.cut``. Never one of them: a changed test, and a test that declares it
    governs a changed path, which runs on top of the budget -- the guard written for this very
    change is the last one to leave out."""
    ordered = sorted(picks.by, key=lambda t: (picks.tier(t), -picks.reach[t], t))
    keep = ordered
    bound = [t for t in ordered if t not in picks.governors]
    if max_files > 0 and len(bound) > max_files:
        floor = sum(1 for t in bound if picks.by[t][1] == RANK_CHANGED)
        near = max(max_files, floor)
        keep = [*bound[:near], *picks.governors]
        sel.cut = [Selected(t, *picks.by[t]) for t in bound[near:]]
    sel.tests = [Selected(t, *picks.by[t]) for t in sorted(keep)]
    sel.near = ordered
    sel.backed = set(picks.routed)


def select(  # noqa: PLR0913 -- the knobs and the stand-ins for git's answers
    tree: Path,
    base: str,
    *,
    max_files: int = 0,
    hub_importers: int = 0,
    max_hops: int = 2,
    name_max_tests: int = 30,
    changed: list[str] | None = None,
    listed: list[str] | None = None,
    idents: dict[str, str] | None = None,
    membership: list[str] | None = None,
    phrases: dict[str, str] | None = None,
    reads: bool = False,
) -> Selection | None:
    """The tests ``tree``'s change reaches since ``base``, each with why and how near. None
    when git could not say what changed.

    ``hub_importers`` (`[gates].unit_tests_hub_importers`) is the importer count from which
    a module is a hub (0 = none): the import walk is cut at one, and a changed hub sets
    ``full``; ``max_hops`` and ``name_max_tests`` are `unit_tests_max_hops` and
    `unit_tests_name_max_tests`. ``max_files`` (`[gates].unit_tests_max_files`, 0 = unlimited) bounds the
    selection: the farthest tests are moved to ``cut`` until it fits, never a changed test.
    ``changed``, ``listed`` and ``idents`` stand in for git's answers (and
    `testidents.changed_identifiers`; ``membership`` the added and removed paths), to select over a checkout of an older commit that
    has no history of its own (the recall replay; ``phrases`` likewise stands in for
    `testidents.changed_phrases`). ``reads`` (`[gates].unit_tests_reads_index`) adds the tests that READ
    a changed path (`ci.testscope_reads`: docs, templates, goldens, the README), at most
    ``max_files`` per path (the nearest by how exactly they name it), the rest reported in ``cut``."""
    changed = changed_files(tree, base) if changed is None else changed
    listed = _listed(tree) if listed is None else listed
    if changed is None or listed is None:
        return None
    sel = Selection(base=base, changed=changed)
    py = [p for p in listed if p.endswith(".py") and (tree / p).is_file()]
    where = PP.testpaths(tree)
    tests = [p for p in listed if is_test_file(p, where) and (tree / p).is_file()]
    sel.known = tests
    pick = _Picks()
    code = _changed_code(tree, changed, where, pick)
    sel.full = _by_conftest(changed, tests, pick, max_files)

    graph = TR.build(tree, py, changed)
    sel.unparsed.extend(graph.unparsed)
    hubs = graph.hubs(hub_importers)
    walked = TR.reach(graph, changed, hubs, max_hops)
    sel.cut_at = sorted(walked.cut_at)
    sel.neutral, sel.full = _hub_answer(tree, base, changed, hubs, sel.full)
    for t, (why, hops) in walked.files.items():
        if t in tests:
            pick.route(t, why, RANK_DIRECT if hops == 1 else RANK_TWO_HOP)

    _by_name(changed, tests, pick, where)
    pick.many(_data_readers(tree, code, tests, pick.reach), RANK_DECLARED, routed=True)
    governors = governed(tree, changed, tests)
    pick.many(governors, RANK_DECLARED, routed=True)
    pick.governors.update(governors)
    if idents is None:
        idents = TI.changed_identifiers(tree, base, [c for c in changed if c in py])
    if membership is None:
        membership = _membership(tree, base)
        if membership is None:  # nobody looked is never "nothing was added"
            sel.full = (
                sel.full or f"git could not say which files were added or removed since {base}"
            )
    packages = TI.listed_packages(membership or [])
    if phrases is None:
        phrases = TI.changed_phrases(tree, base, [c for c in changed if c in py])
    if idents or packages or phrases:  # no changed name or listing, nothing to read the tests for
        texts = {t: TR.read_text_or_empty(tree / t) for t in tests}
        pick.many(TI.spelling_tests(idents, texts, name_max_tests), RANK_DECLARED)
        pick.many(TI.listing_tests(packages, texts, name_max_tests), RANK_DECLARED)
        pick.many(TI.phrase_tests(phrases, texts, name_max_tests), RANK_DECLARED)
    over = _read_paths(tree, code, tests, pick, max_files, reads, name_max_tests)
    _bounded(sel, pick, max_files)
    sel.cut.extend(over)
    return sel


def _read_paths(
    tree: Path, code: list[str], tests: list[str], pick: _Picks, cap: int, on: bool, names: int
) -> list[Selected]:
    """Pick the tests that read a changed path (`testscope_reads`, when ``on``); the ones over the
    fan-out cap come back as ``cut`` entries (never silently dropped). Also picked: the tests that ask for
    one by its name (`named_reads`), unless more than ``names`` do."""
    if not on:
        return []
    pick.many(NR.in_tree(tree, code, tests, names), RANK_DECLARED, routed=True)
    local = Path(tree) / READS_CACHE.parts[0] / READS_CACHE.parts[1]
    # the cache lives in the checkout's local layer, and is never the reason one is created
    index = READS.build(tree, tests, cache=Path(tree) / READS_CACHE if local.is_dir() else None)
    picked, cut = READS.readers(index, code, cap=cap)
    for test, why in picked.items():
        pick.route(test, why, RANK_READS)
    return [Selected(t, why, RANK_READS) for t, why in sorted(cut.items()) if t not in pick.by]


def _membership(tree: Path, base: str) -> list[str] | None:
    """The paths ADDED or REMOVED since ``base`` (committed, staged, unstaged, untracked):
    the changes that alter what a package lists. None when git cannot say."""
    return CH.changed_paths(
        tree, base, include=("committed", "tracked", "untracked"), diff_filter="AD"
    )


def _governs(source: str) -> list[str]:
    """The globs a test module's top-level ``GOVERNS = (...)`` lists; none if it has no such
    literal (or is not valid Python: the import graph reports that on its own)."""
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    for node in module.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "GOVERNS" for t in node.targets
        ):
            try:
                value = ast.literal_eval(node.value)
            except ValueError:
                return []
            if isinstance(value, (tuple, list)):
                return [g for g in value if isinstance(g, str)]
    return []


def governed(tree: Path, changed: list[str], tests: list[str]) -> dict[str, str]:
    """Each test that declares (`GOVERNS`) it checks a path in ``changed``, with why."""
    out: dict[str, str] = {}
    for t in tests:
        if not t.endswith(".py"):
            continue
        try:
            source = (tree / t).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "GOVERNS" not in source:
            continue
        mine = _governs(source)
        hit = next((c for c in changed if any(globs.match(c, g) for g in mine)), "")
        if hit:
            out[t] = f"governs {hit}"
    return out


def _names(text: str, word: str) -> bool:
    """``word`` (a file or directory name) spelt out in ``text``, not inside a longer name:
    `schema.json` in `"fixtures/mcp-schema/schema.json"`, not in `old_schema.json` or
    `schema.json.orig` (a full stop that ends a sentence is not part of a name)."""
    if word not in text:  # the common answer, without a regex
        return False
    return re.search(rf"(?<![\w.-]){re.escape(word)}(?![\w-]|\.\w)", text) is not None


def _data_readers(
    tree: Path, changed: list[str], tests: list[str], reach: Counter[str] | None = None
) -> dict[str, str]:
    """The tests that read a changed data file below a directory holding tests, or one that is no
    code inside a Python package (a template), each with why. A test spells a data file's path out, never imports it, so it is matched on what
    it names: the file's name together with one of its directories below that test
    directory (`fixtures/mcp-schema` and `LICENSE`); failing that, its name OR its
    NEAREST directory -- either part may be built at run time (`FIXTURES /
    "corpus.jsonl"`, `BASELINES / f"{kind}.toml"`), and taking only one would let a noisy
    other part (`fixtures` is in every test that reads any fixture) hide the reader. A
    farther directory alone is never enough. ``reach`` counts, per test, the changed files whose
    name it spells: the budget keeps a test naming six of them before one naming one."""
    homes = {str(d) for t in tests for d in PurePosixPath(t).parents if str(d) != "."}
    where = PP.testpaths(tree)
    sources: dict[str, str] = {}
    seen: dict[tuple[str, str], bool] = {}  # one directory is asked about for every file in it

    def names(test: str, word: str) -> bool:
        if (test, word) not in seen:
            if test not in sources:
                # unreadable: it names nothing, rather than failing the run
                sources[test] = TR.read_text_or_empty(tree / test)
            seen[test, word] = _names(sources[test], word)
        return seen[test, word]

    out: dict[str, str] = {}
    for c in changed:
        if is_test_file(c, where) or PurePosixPath(c).name == "conftest.py":
            continue  # each has its own rule above
        dirs = _data_dirs(tree, c, homes)
        if dirs is None:
            continue
        name = PurePosixPath(c).name
        hit = [t for t in tests if names(t, name) and any(names(t, d) for d in dirs)]
        if not hit:
            hit = [t for t in tests if names(t, name) or (dirs and names(t, dirs[0]))]
        for t in hit:
            out.setdefault(t, f"names data file {c}")
            if reach is not None and names(t, name):  # its file name, not only a shared directory
                reach[t] += 1
    return out


def _data_dirs(tree: Path, path: str, homes: set[str]) -> list[str] | None:
    """`_dirs_below` one of ``homes``; else, for what is no Python code, below the outermost package
    it lies in; None when it is no data file a test reads by its path."""
    dirs = _dirs_below(path, homes)
    if dirs is not None or path.endswith(".py"):
        return dirs
    inside = PurePosixPath(path).parents[:-1]  # the root is no package, whatever it holds
    above = [str(d) for d in inside if (tree / d / "__init__.py").is_file()]
    return _dirs_below(path, set(above[-1:]))


def _dirs_below(path: str, homes: set[str]) -> list[str] | None:
    """The directories between ``path`` and the nearest of ``homes`` above it, nearest first;
    None when none of them is (the repository root aside)."""
    dirs: list[str] = []
    for parent in PurePosixPath(path).parents:
        if str(parent) == ".":
            return None
        if str(parent) in homes:
            return dirs
        dirs.append(parent.name)
    return None


def pytest_at(tokens: list[str]) -> int:
    """The index of the token that runs pytest, else -1 (the pytest adapter's reading)."""
    return PT.pytest_at(tokens)


def runs_pytest(command: str) -> bool:
    """Whether the command ITSELF names pytest (`run_command` would otherwise synthesize
    ``pytest -q`` for a pytest project whose command is ``make test``)."""
    return PT.runs_pytest(command)


def run_command(configured: str, tests: list[str], root: Path, cfg=None) -> str:
    """A command that runs ``tests`` the way the project runs its suite, in parallel: the
    configured command read and narrowed by the test runner that recognises it
    (`ddflow.services.testrunner`; ``cfg`` or the ``root``'s `[test_runner]` may declare one).
    A command no runner recognises is narrowed as pytest's when the project is one, else "":
    the files are the answer then. A non-empty compound command, a non-Python test FILE, and any
    test FILE given to a non-Python runner return "" too: test-scope callers fall back to the
    configured whole suite; other callers report that a narrow run is unavailable, rather than
    dropping one runner or matching no test (B6b447407d5)."""
    if configured.strip() and single_invocation(configured) is None:
        return ""
    runner = TRN.resolve(configured, cfg, root)
    if any(
        is_test_file(t)
        and (not t.endswith(".py") or (runner is not None and runner is not TRN.PYTEST))
        for t in tests
    ):
        return ""
    return (runner or TRN.PYTEST).narrow(configured, tests, root)


def fail_fast(command: str, cfg=None, root: Path | None = None) -> bool:
    """Whether a test command stops at its first failure, as its runner reads it; a command no
    runner recognises is read as pytest's (the conservative reading: unreadable stops)."""
    return TRN.reader_for(command, cfg, root).stops_early(command)
