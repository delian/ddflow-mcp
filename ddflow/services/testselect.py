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
  a directory holding tests: a test reads one by its path, never by an import
  (`_data_readers` says how it is matched).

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
import shlex
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ..core import globs
from ..infra import git as GIT
from . import changes as CH
from . import gates as G
from . import testidents as TI
from . import testreach as TR
from .ci import testscope_reads as READS

#: The reads index's cache, in the checkout's git-ignored local layer.
READS_CACHE = Path(".ddflow") / "local" / "cache" / "test-reads.json"

#: A test file by name, in the conventions of pytest, Jest/Vitest and Go.
_TEST_FILE = re.compile(
    r"(?:^|/)(?:test_[^/]*\.py|[^/]*_test\.py|[^/]*\.(?:test|spec)\.[cm]?[jt]sx?|[^/]*_test\.go)$"
)


#: A stem this short (`db`, `io`) is inside too many test names to mean anything.
_MIN_STEM = 3


def is_test_file(path: str) -> bool:
    return bool(_TEST_FILE.search(path))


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


def _by_name(changed: list[str], tests: list[str], pick: _Picks) -> None:
    stems = {PurePosixPath(c).stem for c in changed if not is_test_file(c)}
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
    ``max_files`` go to ``sel.cut`` (a changed test is never one of them)."""
    ordered = sorted(picks.by, key=lambda t: (picks.tier(t), -picks.reach[t], t))
    keep = ordered
    if max_files > 0 and len(ordered) > max_files:
        floor = sum(1 for t in ordered if picks.by[t][1] == RANK_CHANGED)
        keep = ordered[: max(max_files, floor)]
        sel.cut = [Selected(t, *picks.by[t]) for t in ordered[len(keep) :]]
    sel.tests = [Selected(t, *picks.by[t]) for t in sorted(keep)]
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
    tests = [p for p in listed if is_test_file(p) and (tree / p).is_file()]
    pick = _Picks()
    for c in changed:
        if is_test_file(c) and (tree / c).exists():
            pick.route(c, "changed", RANK_CHANGED)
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

    _by_name(changed, tests, pick)
    pick.many(_data_readers(tree, changed, tests, pick.reach), RANK_DECLARED, routed=True)
    pick.many(governed(tree, changed, tests), RANK_DECLARED, routed=True)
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
    over = _read_paths(tree, changed, tests, pick, max_files, reads)
    _bounded(sel, pick, max_files)
    sel.cut.extend(over)
    return sel


def _read_paths(
    tree: Path, changed: list[str], tests: list[str], pick: _Picks, cap: int, on: bool
) -> list[Selected]:
    """Pick the tests that read a changed path (`testscope_reads`, when ``on``); the ones over the
    fan-out cap come back as ``cut`` entries (never silently dropped)."""
    if not on:
        return []
    local = Path(tree) / READS_CACHE.parts[0] / READS_CACHE.parts[1]
    # the cache lives in the checkout's local layer, and is never the reason one is created
    index = READS.build(tree, tests, cache=Path(tree) / READS_CACHE if local.is_dir() else None)
    picked, cut = READS.readers(index, [c for c in changed if not is_test_file(c)], cap=cap)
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
    """The tests that read a changed data file below a directory holding tests, each with
    why. A test spells a data file's path out, never imports it, so it is matched on what
    it names: the file's name together with one of its directories below that test
    directory (`fixtures/mcp-schema` and `LICENSE`); failing that, its name OR its
    NEAREST directory -- either part may be built at run time (`FIXTURES /
    "corpus.jsonl"`, `BASELINES / f"{kind}.toml"`), and taking only one would let a noisy
    other part (`fixtures` is in every test that reads any fixture) hide the reader. A
    farther directory alone is never enough. ``reach`` counts, per test, the changed files whose
    name it spells: the budget keeps a test naming six of them before one naming one."""
    homes = {str(d) for t in tests for d in PurePosixPath(t).parents if str(d) != "."}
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
        if is_test_file(c) or PurePosixPath(c).name == "conftest.py":
            continue  # each has its own rule above
        dirs = _dirs_below_tests(c, homes)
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


def _dirs_below_tests(path: str, homes: set[str]) -> list[str] | None:
    """The directories between ``path`` and the nearest directory holding tests, nearest
    first; None when no directory above it (the repository root aside) holds tests."""
    dirs: list[str] = []
    for parent in PurePosixPath(path).parents:
        if str(parent) == ".":
            return None
        if str(parent) in homes:
            return dirs
        dirs.append(parent.name)
    return None


def pytest_at(tokens: list[str]) -> int:
    """The index of the token that runs pytest (`pytest`, `py.test`, by file name), else -1."""
    return next(
        (i for i, t in enumerate(tokens) if PurePosixPath(t).name in ("pytest", "py.test")), -1
    )


def runs_pytest(command: str) -> bool:
    """Whether the command ITSELF names pytest (`run_command` would otherwise synthesize
    ``pytest -q`` for a pytest project whose command is ``make test``)."""
    try:
        return pytest_at(shlex.split(command)) >= 0
    except ValueError:
        return False


#: Short pytest options that take the rest of their token (or the next word) as a value:
#: `-rx` is a summary selector, not `-x`.
_VALUE_SHORT = frozenset("rkmnpcoW")


def _short_cluster_exits_first(token: str) -> bool:
    """Whether the short-option cluster ``token`` (`-qx`) holds `x` before a value option."""
    if not token.startswith("-") or token.startswith("--"):
        return False
    for ch in token[1:]:
        if ch == "x":
            return True
        if ch in _VALUE_SHORT:
            return False
    return False


#: Shell syntax this reading does not model (comments, subshells, `$` expansions and command
#: substitution, backticks, escapes and line continuations): outside quotes, and inside double
#: quotes where `$`, a backtick and a backslash still act, a command with any is "cannot tell".
_UNMODELLED = frozenset("()`#$\\")


def _newlines_as_separators(command: str) -> str:
    """``command`` with each newline outside quotes made a `;` (the shell ends a command there).
    A ValueError for syntax this reading does not model (`_UNMODELLED` outside quotes), which
    `fail_fast` reads as "cannot tell" and so as a command that may stop early."""
    out: list[str] = []
    quote = ""
    for ch in command:
        if quote:
            if quote == '"' and ch in "$`\\":
                raise ValueError(f"unmodelled shell syntax {ch!r} in double quotes")
            quote = "" if ch == quote else quote
            out.append(ch)
        elif ch in _UNMODELLED:
            raise ValueError(f"unmodelled shell syntax {ch!r}")
        elif ch in "'\"":
            quote = ch
            out.append(ch)
        else:
            out.append(" ; " if ch == "\n" else ch)
    return "".join(out)


#: The control operators that end one invocation and start another.
_SEPARATORS = frozenset({";", ";;", "|", "||", "|&", "&", "&&"})


def _segments(command: str) -> list[list[str]]:
    """``command``'s words cut at shell control operators (`&&`, `||`, `;`, `|`) and at the
    newlines that end a command: one list per invocation. A ValueError for a command shlex
    cannot read."""
    lex = shlex.shlex(_newlines_as_separators(command), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""  # comments are already dropped, by the shell's rule
    segments: list[list[str]] = [[]]
    for word in lex:
        if word in _SEPARATORS:  # a redirection (`<`, `>`, `2>&1`) stays in its invocation
            segments.append([])
        else:
            segments[-1].append(word)
    return segments


def _inline_addopts(tokens: list[str]) -> list[str]:
    """``tokens`` with the options of an inline `PYTEST_ADDOPTS=...` (also after `env`) spliced in
    where it stands: pytest reads them as if written there."""
    out: list[str] = []
    for token in tokens:
        out.append(token)
        if token.startswith("PYTEST_ADDOPTS="):
            out.extend(shlex.split(token.partition("=")[2]))
    return out


def _maxfail_stops(tokens: list[str], i: int) -> bool:
    """Whether the `--maxfail` at ``tokens[i]`` sets a limit: zero in any spelling is none."""
    token = tokens[i]
    value = (
        token.partition("=")[2] if "=" in token else (tokens[i + 1] if i + 1 < len(tokens) else "")
    )
    try:
        return int(value.strip()) != 0
    except ValueError:
        return True  # a missing or unreadable limit


def _stops_early(tokens: list[str]) -> bool:
    """One invocation's last word on stopping at the first failure; the options of an inline
    `PYTEST_ADDOPTS=...` count as written."""
    stops = False
    tokens = _inline_addopts(tokens)
    for i, t in enumerate(tokens):
        if t == "--exitfirst" or _short_cluster_exits_first(t):
            stops = True
        elif t.startswith("--maxfail"):
            stops = _maxfail_stops(tokens, i)
    return stops


#: The programs a test command may start with and still pass an option appended to its end to
#: pytest: pytest itself and the Python runners that hand their arguments on. Anything else (a
#: shell, `env`, `xargs`, `tox`, a script) may take the argument for itself.
_PASSES_ARGUMENTS = frozenset(
    {
        "pytest",
        "py.test",
        "python",
        "python3",
        "uv",
        "uvx",
        "poetry",
        "pipenv",
        "pdm",
        "hatch",
        "rye",
    }
)


#: Launcher options that take the next word as their value (`uv run --with pytest-xdist pytest`).
_LAUNCH_VALUES = frozenset(
    {"--with", "--python", "-p", "--extra", "--group", "--directory", "--project", "-C", "-W", "-X"}
)
#: Package-manager launchers whose `run` hands its arguments on, and Python itself.
_RUNNERS = frozenset({"uv", "poetry", "pipenv", "pdm", "hatch", "rye"})  # not uvx: `uvx <tool>`


#: Launcher options known to take no value. Any other option may take the next word as one, which
#: would shift what is read as the program: it is not skipped, and the command is not appendable.
_LAUNCH_FLAGS = frozenset(
    {"-q", "--quiet", "-v", "--verbose", "--no-project", "--frozen", "--locked", "--offline",
     "--no-sync", "--isolated", "--no-dev", "-u", "-B", "-O", "-E", "-s", "-S", "-I", "-P", "-b"}
)  # fmt: skip


def _skip_options(words: list[str], i: int) -> int:
    """The index of the first word from ``i`` that is no option or option value. A ValueError for
    an option this reading does not know (it may take a value)."""
    while i < len(words) and words[i].startswith("-") and words[i] != "-m":
        if words[i] in _LAUNCH_VALUES:
            i += 2
        elif words[i] in _LAUNCH_FLAGS:
            i += 1
        else:
            raise ValueError(f"unknown launcher option {words[i]!r}")
    return i


def _is_pytest(word: str) -> bool:
    return PurePosixPath(word).name in ("pytest", "py.test")


def _is_python(word: str) -> bool:
    name = PurePosixPath(word).name
    return name in ("python", "python3") or re.fullmatch(r"python3\.\d+", name) is not None


def _after_python(words: list[str], i: int) -> bool:
    """``words[i:]`` is `python [options] -m pytest ...`."""
    i = _skip_options(words, i)
    return i + 1 < len(words) and words[i] == "-m" and _is_pytest(words[i + 1])


def _passes_arguments(words: list[str]) -> bool:
    """Whether ``words`` run pytest only through programs known to hand arguments on, in an order
    that is known to work: `[VAR=x] pytest`, `[VAR=x] python [options] -m pytest`, or
    `[VAR=x] <runner> [options] run [options] (pytest | python [options] -m pytest)` where the
    runner is uv, poetry, pipenv, pdm, hatch or rye (`uvx <tool>` has no `run` and is not accepted).
    Anything else may take an appended option."""
    try:
        return _walk_launchers(words)
    except ValueError:
        return False


def _walk_launchers(words: list[str]) -> bool:
    i = 0
    while i < len(words) and re.fullmatch(r"[A-Za-z_]\w*=.*", words[i]):
        i += 1
    if i >= len(words):
        return False
    first = words[i]
    if _is_pytest(first):
        return True
    if _is_python(first):
        return _after_python(words, i + 1)
    if PurePosixPath(first).name not in _RUNNERS:
        return False
    i = _skip_options(words, i + 1)
    if i >= len(words) or words[i] != "run":
        return False
    i = _skip_options(words, i + 1)
    if i >= len(words):
        return False
    if _is_pytest(words[i]):
        return True
    return _is_python(words[i]) and _after_python(words, i + 1)


def is_compound(command: str) -> bool:
    """Whether an option appended at the end of ``command`` may not reach its pytest: more than
    one invocation (`a && b`, `a; b`, a pipe, two lines), a trailing terminator (`pytest;`), a
    path to pytest that is not through a known Python launcher (a shell, `env`, `xargs`,
    `csh`...), a bare `--` (the rest is positional), or a command that cannot be read."""
    try:
        segments = [segment for segment in _segments(command) if segment]
    except ValueError:
        return True
    ends_open = command.rstrip(" \t\r").endswith(("\n", ";", "&", "|", "\\"))
    if len(segments) != 1 or ends_open or "--" in segments[0]:
        return True
    return not _passes_arguments(segments[0])


def fail_fast(command: str) -> bool:
    """Whether a test command stops at its first failure: `-x`, a cluster holding it (`-qx`) or
    `--exitfirst` turn it on, `--maxfail N` sets the limit (zero is unlimited); as in pytest the
    LAST of these wins within one invocation (`-x --maxfail=0` runs on, `--maxfail=0 -x` stops).
    In a command of several invocations (`a && b`) any one that stops early counts: the others
    may never run."""
    try:
        return any(_stops_early(segment) for segment in _segments(command))
    except ValueError:
        return True  # cannot tell: do not read a missing failure line as a pass


def run_command(configured: str, tests: list[str], root: Path) -> str:
    """A command that runs ``tests`` the way the project runs its suite, in parallel.

    Built from the configured unit_tests command when it runs pytest: its runner prefix
    (`uv run pytest`) and its options (`--timeout=420`, `-n 48`) are kept, the path
    arguments are replaced by the selected files. `-n {workers}` is added when the command
    chose no worker count and the project declares pytest-xdist. "" when the project
    does not run pytest: the files are the answer then.

    An entry may be a test FILE or a pytest NODE ID (`tests/x.py::test_y`), so callers
    that name one test (`bug fixed --regression-test`, B-bugfix-verified) can run it
    through the project's own runner prefix rather than a second command.
    """
    py_tests = [t for t in tests if t.endswith(".py") or "::" in t]
    if not py_tests:
        return ""
    try:
        tokens = shlex.split(configured) if configured.strip() else []
    except ValueError:
        tokens = []
    at = pytest_at(tokens)
    if at >= 0:
        cmd = [*tokens[: at + 1], *_without_test_locations(tokens[at + 1 :], root)]
    elif G.uses_pytest(root):
        cmd = ["pytest", "-q"]
    else:
        return ""
    if G.runs_pytest_serially(shlex.join(cmd)) and G.declares_xdist(root):
        cmd += ["-n", "{workers}"]
    if all("::" in t for t in py_tests):
        # A run made only of NAMED tests (node ids): the suite's marker filter (`-m 'not slow'` in
        # addopts) must not deselect it, or a slow regression test runs nothing (Bc332daa185).
        cmd += ["-m", ""]
    # `{workers}` is the run-time worker count (services/workers.py); join would quote it.
    return shlex.join([*cmd, *py_tests]).replace("'{workers}'", "{workers}")


#: pytest options whose value is the NEXT token. A value is never a test location, even
#: when it names a directory (`--rootdir tests`).
_VALUE_FLAGS = frozenset(
    {"-c", "-p", "-k", "-m", "-o", "-W", "-n", "--rootdir", "--confcutdir", "--basetemp",
     "--ignore", "--ignore-glob", "--deselect", "--timeout", "--maxfail", "--numprocesses",
     "--dist", "--durations", "--junitxml", "--cov", "--cov-report", "--log-level"}
)  # fmt: skip


def _without_test_locations(args: list[str], root: Path) -> list[str]:
    """``args`` minus the TEST LOCATIONS it names (`tests/`, `tests/test_x.py`,
    `tests/test_x.py::test_y`), so the selected files replace them. Everything else is
    kept -- an option's value above all, even one naming a file (`-c pytest.ini`). A test file
    ``root`` lacks is a location too: a command narrowed on a branch names files the base has
    not, and pytest aborts over one (B-baseline-branch-only-test-no-tests-ran)."""
    out: list[str] = []
    for i, t in enumerate(args):
        value_of_flag = i > 0 and args[i - 1] in _VALUE_FLAGS
        location = "::" in t or (root / t).is_dir() or is_test_file(t)
        if t.startswith("-") or value_of_flag or not location:
            out.append(t)
    return out
