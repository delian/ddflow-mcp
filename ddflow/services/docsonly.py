"""Which tasks changed only documents (bug B-research-task-cannot-complete-docs-only).

Kept beside the gates, not in them: `gates.status` and `completion` both ask it, and the gates
package re-exports every public definition it makes."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from ..adapters import git as GIT
from ..config import Config
from ..core.bookkeeping import is_log_layer, is_state
from ..core.globs import inside
from ..core.model import Item
from ..infra import tomlcfg
from ..infra import worktree as W
from . import commentsyntax as CS
from . import testreach as TR
from .ci import named_reads as NR
from .ci import testscope_reads as READS
from .ownspan import branch_paths, landed_spans, own_fork
from .pyinert import _ast_unchanged, _is_regular, _mode, _py_ast_equal, _show  # noqa: F401
from .testselect import is_test_file, run_command

#: The gates a TRIVIAL change (format-only / docs / comment, hence behavior-preserving)
#: skips: the two cross-family review gates and the whole-suite ci gate. Everything else
#: in the pipeline stays owed -- in particular `unit_tests`, whose scope is then the
#: selected tests, and `merge`.
TRIVIAL_EXCUSED_GATES: tuple[str, ...] = ("rubber_duck", "critic", "ci")


def _trivial_pipeline(gates: list[str]) -> list[str]:
    """``gates`` minus the review + full-ci gates a behavior-preserving change skips."""
    excused = set(TRIVIAL_EXCUSED_GATES)
    return [g for g in gates if g not in excused]


def _uncommitted_not_in(tree: Path) -> bool:
    """Uncommitted work the committed-diff path list cannot name: an untracked non-state
    file, or a dirty TRACKED or staged file -- in ``paths`` or not. `trivial` is only a claim
    about a clean, committed tree, so any such work fails closed (rubber_duck, critic)."""
    listed = GIT.files(tree, "untracked")
    if listed is None:
        return True  # could not list untracked: fail closed, never read as "none"
    if any(not is_state(p) for p in listed):
        return True
    # `git diff HEAD` compares WORKTREE to HEAD and misses an index-only staged edit (git add,
    # then restore the worktree). Compare both the worktree and the index to HEAD. ANY path
    # here read as differing from HEAD -- in ``paths`` or not -- is uncommitted work, so it
    # fails closed (a staged logic edit to a file the committed change also touches must not
    # ride a comment-only commit past the trivial tier; grok/deepseek critic).
    for args in (("--name-only",), ("--cached", "--name-only")):
        dirty = W.git(tree, "diff", "HEAD", *args)
        if not dirty.ok or dirty.out.splitlines():
            return True
    return False


def _item_tree(item: Item, repo) -> Path | None:
    """The item's worktree (or ``repo`` when it has none), or None when there is no readable
    tree in which to check for uncommitted work."""
    if repo is None:
        return None
    tree = W.load_path(repo, item.worktree) if item.worktree else repo
    return tree if tree is not None and tree.is_dir() else None


def diff_is_trivial(item: Item, cfg: Config, repo, paths: list[str] | None) -> bool:
    """Did this TASK change no behavior (`trivial_kind` names which way)? See there."""
    return bool(trivial_kind(item, cfg, repo, paths))


def trivial_kind(item: Item, cfg: Config, repo, paths: list[str] | None) -> str:
    """`_trivial_kind_raw`, except that, once a project opts in, a change a test the unit_tests command cannot run reads
    (a Go or JavaScript test that opens a changed document) is code: its project's own pipeline,
    `ci` included, is the only run that reaches it."""
    kind = _trivial_kind_raw(item, cfg, repo, paths)
    if kind in ("", "python") or not paths:
        return kind
    tree, asked = _item_tree(item, repo), list(paths)
    if item.landed_after and repo is not None:
        # the tests that read it are the repository's now, and the range leaves out what the base had
        own = branch_paths(item, repo)
        if own is None or _tests_edited(cfg, repo):
            return ""
        tree, asked = repo, sorted({*paths, *own})
    if tree is not None and _foreign_reader(cfg, tree, asked):
        return ""
    return kind


def _tests_edited(cfg: Config, repo) -> bool:
    """Whether a tracked file in this checkout that is a test, or whose committed version holds one or
    embeds a document, differs from its commit: what reads the change cannot be told from the files
    then. True when git cannot answer."""
    edited = GIT.paths(repo, "diff", "--name-only", "--no-renames", "HEAD")
    if edited is None:
        return True
    st = CS.settings(cfg)
    return any(
        _is_test_source(p, st)
        or _HOLDS_TEST.search((_show(repo, "HEAD", p) or b"").decode("utf-8", "replace"))
        for p in edited
        if not is_log_layer(p)
    )


def _foreign_reader(cfg: Config, tree: Path, paths: list[str]) -> bool:
    """Whether a changed path has a reader only the project's `ci` is sure to run (`_needs_ci`)."""
    return _needs_ci(cfg, tree, *tests_reading(cfg, tree, paths))


def unit_tests_runs(cfg: Config, tree: Path, test: str, command: str) -> bool:
    """Whether the `unit_tests` ``command`` narrowed to ``test`` runs it: a pytest test FILE (a
    helper alone collects nothing) that the command's runner accepts. No command: by name only."""
    if not (test.endswith(".py") and is_test_file(test)):
        return False
    return not command or bool(run_command(command, [test], tree, cfg))


def _unit_command(root: Path) -> str:
    """`[gate.unit_tests] command` through the layers `load_gates` reads, last wins. Read here:
    the gates package imports this module, and only a project sets the command."""
    command = ""
    for path in tomlcfg.config_paths(root, "gates.toml"):
        if path.is_file():
            table = (tomlcfg.read_toml(path).get("gate") or {}).get("unit_tests") or {}
            command = str(table.get("command", command))
    return command


def _needs_ci(cfg: Config, tree: Path, picked: dict[str, str], cut: dict[str, str]) -> bool:
    """Whether a reader is out of the narrowed `unit_tests` run's reach: one it cannot execute, or
    one cut at the fan-out budget (it is not in the narrowed run)."""
    if cut:
        return True
    if not picked:
        return False
    command = _unit_command(W.repo_root(tree))
    return not all(unit_tests_runs(cfg, tree, t, command) for t in picked)


def _trivial_kind_raw(item: Item, cfg: Config, repo, paths: list[str] | None) -> str:
    """How this TASK changed no behavior: "docs" (every path a document or ddflow record),
    "comment" (format-only or comment-only code, beside any documents), "docstring" (as
    "comment", but a docstring changed too, and a docstring is data a test can read), "python"
    (the default tier: documents, or Python files that parse the same), or "" (it
    may change behavior). Such a change runs the TRIVIAL tier: it skips
    the cross-family review (`rubber_duck` + `critic`) and the whole-suite `ci`, and still
    owes a SCOPED `unit_tests` run and a no-behavior-change declaration (`completion.verdict`
    records it). A logic change -- one whose diff changes code -- is never trivial: the
    answer is derived from the ACTUAL diff (never the declared globs), and anything git
    cannot read is "not trivial", never a guess. A promotion, a phase and a non-task never
    qualify, and so does a tree with uncommitted work the committed-diff path list cannot
    name (an untracked file, or a dirty tracked file outside the change)."""
    if item.kind != "task" or item.promote_to:
        return ""
    if not paths:
        return ""
    st = CS.settings(cfg)
    if st.tier == "off":
        return ""
    if item.landed_before and item.landed_after and repo is not None:
        return _landed_kind(item, cfg, repo, paths, st)
    tree = _item_tree(item, repo)
    if tree is None:
        # No tree to inspect: a pure path-list judgement. Uncommitted work lives in a
        # tree; with none there is none to fail closed on.
        docs = diff_is_docs_only(item, cfg, list(paths))
        return ("python" if st.tier == "python" else "docs") if docs else ""
    if _uncommitted_not_in(tree):
        return ""
    if diff_is_docs_only(item, cfg, paths):
        return "python" if st.tier == "python" else "docs"
    if st.tier == "docs":  # a source edit, a comment included, is code
        return ""
    return _unlanded_source_kind(item, cfg, repo, tree, paths, st)


def _unlanded_source_kind(
    item: Item, cfg: Config, repo, tree: Path, paths: list[str], st: CS.Settings
) -> str:
    """The kind of a change to source files in the item's own ``tree``: its committed change from
    where it left the base; an uncommitted edit of a changed file fails closed."""
    if item.merged_sha or item.landed_after:  # landed, and which commits did it is not on record
        return ""
    fork = own_fork(item, tree, item.base or W.default_branch(repo))
    if not fork:
        return ""
    # `:(literal)` on each path: `git diff` path args are glob patterns too, so a tracked
    # file that does not glob-match its own name (``[a].py`` as a char class) would read as
    # an empty diff and skip the dirty fail-close.
    tracked = W.git(tree, "diff", "HEAD", "--", *(f":(literal){p}" for p in paths))
    if not tracked.ok or tracked.out.strip():
        return ""
    kind = _span_kind(cfg, tree, (fork, "HEAD", paths), st)
    return "" if kind == "docs" else kind  # no code at all: `diff_is_docs_only` has answered for it


def _landed_kind(item: Item, cfg: Config, repo, paths: list[str], st: CS.Settings) -> str:
    """The kind of a change that landed, judged on exactly the commits that landed, by the rules
    of an unlanded one (operator, Q01ea505abb). What lies uncommitted in a checkout by now is not
    the item's."""
    if diff_is_docs_only(item, cfg, paths, repo):
        return "python" if st.tier == "python" else "docs"
    if st.tier == "docs":
        return ""
    kinds = [_span_kind(cfg, repo, span, st) for span in landed_spans(item, repo, paths)]
    if not kinds or not all(kinds):
        return ""
    # one span may hold documents only, not all: `diff_is_docs_only` has answered for those, or the
    # project pinned a pipeline of its own for tasks and keeps it whole
    return next((k for k in ("docstring", "comment", "python") if k in kinds), "")


def _span_kind(cfg: Config, tree, span: tuple[str, str, list[str]], st: CS.Settings) -> str:
    """How the committed change ``span`` (old, new, paths) alters no behavior, "" when it may."""
    old, new, paths = span
    if st.tier == "python":  # the tier as it was before the knob: comments are not read
        return "python" if _ast_unchanged(tree, old, paths, directive=None, head=new) else ""
    inert = _inert_paths(cfg, paths, st)
    code = [p for p in paths if p not in inert]
    kinds = [_path_kind(tree, (old, new), p, st) for p in code]
    if not all(kinds):
        return ""
    if not kinds:
        return "docs"
    return "docstring" if "docstring" in kinds else "comment"


def _inert_paths(cfg: Config, paths: list[str], st: CS.Settings) -> set[str]:
    """The ``paths`` that are no code: ddflow's own records and `[gates].doc_globs` documents
    that are prose (`[enforce].doc_globs`) and not source in a language `commentsyntax` describes:
    a script or data file under a docs tree is code here. Beside format-only code they do not stop
    the trivial tier."""
    return {
        p
        for p in paths
        if is_log_layer(p)
        or (
            CS.syntax_for(p, st.syntaxes) is None
            and any(inside(p, d) for d in cfg.gates.doc_globs)
            and any(inside(p, d) for d in cfg.enforce.doc_globs)
        )
    }


def _path_kind(tree, span: tuple[str, str], path: str, st: CS.Settings) -> str:
    """ "comment", "docstring" or "" for one changed source file: Python by its parse tree, any
    other language `commentsyntax` describes by its whole-line-comment rule, an unknown language
    as code. A file that is no regular file, changed mode, is new or unreadable is code."""
    base, head = span
    syn = CS.syntax_for(path, st.syntaxes)
    if syn is None:
        return ""
    if not _is_regular(tree, base, path) or not _is_regular(tree, head, path):
        return ""
    if _mode(tree, base, path) != _mode(tree, head, path):
        return ""
    if syn.exact == "python":
        if _ast_unchanged(tree, base, [path], directive=st.directive, head=head):
            return "comment"
        if _ast_unchanged(tree, base, [path], docstrings=True, directive=st.directive, head=head):
            # a doctest (`>>>`) in either version is executed by the project's own runner
            both = (_show(tree, base, path) or b"") + (_show(tree, head, path) or b"")
            return (
                "" if any(m.encode() in both for m in CS.EXECUTED_EXAMPLE_MARKERS) else "docstring"
            )
        return ""
    before, after = _show(tree, base, path), _show(tree, head, path)
    if before is None or after is None:
        return ""
    try:
        return CS.text_kind(before.decode("utf-8"), after.decode("utf-8"), syn, st.directive)
    except UnicodeDecodeError:
        return ""


def diff_is_docs_only(item: Item, cfg: Config, paths: list[str] | None, repo=None) -> bool:
    """Did this TASK change only documents (every ACTUAL changed path inside
    `[gates].doc_globs`)? Then it runs the doc pipeline: a research or docs task made through
    the MCP, which has no `--kind`, has no code for `unit_tests` or an independent reviewer to
    judge (B-research-task-cannot-complete-docs-only). The ACTUAL diff decides, never the
    declared globs (B-na-required-gate): no readable diff, an empty one, a promotion and a
    phase are never docs-only. With a ``repo``, a landed item's own branch is asked too: code of
    its that the base held already is not in ``paths``. A `research` item whose kind the project pinned in
    `[gates].kind_pipelines` keeps that pipeline."""
    if item.kind not in ("task", "research") or item.kind in cfg.gates.kind_pipelines:
        return False
    if item.promote_to or not paths or not cfg.gates.doc_globs:
        return False
    # ddflow's own log layer (event shards, blobs) is no code either, once the project opts in;
    # its config is a deliverable
    log = CS.settings(cfg).tier in CS.OPTED_IN

    def documents(found: list[str]) -> bool:
        return all(
            (log and is_log_layer(p)) or any(inside(p, d) for d in cfg.gates.doc_globs)
            for p in found
        )

    if not documents(paths):
        return False
    own = [] if repo is None else branch_paths(item, repo)
    return own is not None and documents(own)


_TEST_DIRS = frozenset({"test", "tests", "__tests__", "spec", "specs", "t"})
#: Data and documents: under a test directory these are read, never run.
_DATA_SUFFIXES = (
    ".json", ".jsonl", ".ndjson", ".toml", ".yaml", ".yml", ".ini", ".cfg", ".txt", ".md", ".mdx",
    ".rst", ".adoc", ".csv", ".tsv", ".xml", ".html", ".css", ".svg", ".png", ".jpg", ".jpeg",
    ".gif", ".pdf", ".ambr", ".snap", ".golden", ".sse", ".gz", ".zip", ".bin", ".dat", ".lock",
    ".log", ".env", ".pem", ".crt", ".j2", ".jinja", ".typed", ".pyc",
)  # fmt: skip
_DATA_NAMES = frozenset({"license", "notice", "copying", "authors", "readme", "changelog"})
#: A source file outside the test names that still holds a test, or builds a document into the
#: program: Rust test attributes and includes, C/C++ embeds and test macros, `go:embed`, in-source
#: vitest, .NET and JVM test annotations, D and Zig test blocks, a JavaScript document import.
_HOLDS_TEST = re.compile(
    r"#!?\[\s*(?:cfg\([^\]]*\btest\b|(?:\w+::)*\w*test\w*\b)|include(?:_str|_bytes)?!"
    r"|#\s*embed\b|\.incbin|go:embed|import\.meta\.vitest|\bTEST(?:_CASE|_F|_P)?\s*\("
    r"|\[(?:Fact|Theory|Test|TestMethod|TestCase)\b|@Test\b|\bXCTestCase\b|\bextends\s+TestCase\b"
    r"""|^\s*(?:unittest\b|test\s+")|(?:\bfrom|\brequire\()\s*["'][^"'\n]*\.(?:mdx?|rst|adoc|txt)["']""",
    re.MULTILINE,
)
_TEST_NAME = re.compile(r"(?:^test_|_tests?\.|\.tests?\.|_spec\.|\.spec\.|Tests?\.[A-Za-z]+$)")


def is_test_path(path: str) -> bool:
    """Whether ``path`` is a test in any language: a known test file name (pytest, Jest, Go), a
    `test_*`/`*_test.*`/`*.spec.*` style name, or a file under a `tests`-like directory."""
    parts = path.split("/")
    return (
        is_test_file(path)
        or bool(_TEST_NAME.search(parts[-1]))
        or any(d in _TEST_DIRS for d in parts[:-1])
    )


def _declared(path: str, globs: tuple[str, ...]) -> bool | None:
    """What `[gates].inert_test_paths` says of ``path``: the last matching glob wins (`!` = not a
    test), None when none matches."""
    said = None
    for g in globs:
        if inside(path, g.removeprefix("!")):
            said = not g.startswith("!")
    return said


def _is_test_source(path: str, st: CS.Settings) -> bool:
    """A test file proper: what the project declares, else a recognised test name, or any file
    under a test-like name that is not data or a document: a check script in a language nothing
    here describes is run too (data under `tests/` is read, not run)."""
    said = _declared(path, st.test_paths)
    if said is not None:
        return said
    if is_test_file(path):
        return True
    if not is_test_path(path):
        return False
    name = path.rsplit("/", 1)[-1].lower()
    return CS.syntax_for(path, st.syntaxes) is not None or not (
        name.startswith(".") or name in _DATA_NAMES or name.endswith(_DATA_SUFFIXES)
    )


def _outside_python(
    tree: Path, listed: list[str], tests: list[str], code: list[str], st: CS.Settings
) -> dict[str, str]:
    """Readers of a changed DOCUMENT that no reading of the source can rule out. Only Python
    tests are indexed by what they read; any other test may read any file (a helper, a computed
    path, an idiom not listed), so each counts, as does a source holding an inline test or a
    build-time embed. A code file's readers stay those that spell or walk to it.
    `[gates].inert_test_paths` `!GLOB` takes files out."""
    doc = next((c for c in code if CS.syntax_for(c, st.syntaxes) is None), None)
    if doc is None:
        return {}
    why = f"a test outside Python, which may read {doc}"
    out = {t: why for t in tests if not t.endswith(".py")}
    for p in sorted(set(listed) - set(tests)):
        name = p.lower()
        if name.endswith((".py", ".pyi", *_DATA_SUFFIXES)) or is_log_layer(p):
            continue
        if _declared(p, st.test_paths) is not False and _HOLDS_TEST.search(
            TR.read_text_or_empty(Path(tree) / p)
        ):
            out[p] = why
    return out


def _names(text: str, path: str) -> bool:
    """Whether test source ``text`` spells ``path`` (or, for a path in a directory, its base
    name): a language-neutral read of a file by its name."""
    base = path.rsplit("/", 1)[-1]
    # a base name under three characters (`ci`) is inside too many sources to mean a read
    return path in text or (bool(base[2:]) and base in text)


def tests_reading(
    cfg: Config, tree: Path, paths: list[str]
) -> tuple[dict[str, str], dict[str, str]]:
    """``(picked, cut)`` test files and why, for a change that alters no behavior: the tests that
    READ a changed file (`[gates].unit_tests_reads_index`: a doc, a template, a golden, the README,
    lesson L0fcf86afa6) and the test files the change itself edits. ``cut`` holds the readers past
    `[gates].unit_tests_max_files`. The discovery reads test sources only: a check script or an
    inline `ci` command is found only when `[gates].inert_test_paths` declares it.

    Tests are found in every language, not by pytest file names: a Python test by the reads index
    (paths it opens, globs, owned goldens), any test file by spelling the changed path or its base
    name in its source, and, for a changed document, every test outside Python
    (`_outside_python`)."""
    code = [p for p in paths if not is_log_layer(p)]
    if not code:
        return {}, {}
    st = CS.settings(cfg)
    picked = {  # an edited test runs itself; an edited helper is no test to run
        p: "a test file the change edits"
        for p in code
        if _is_test_source(p, st) and (is_test_file(p) or _declared(p, st.test_paths))
    }
    if cfg.gates.unit_tests_reads_index != "on":
        return picked, {}
    listed = GIT.files(tree, "all")
    if listed is None:  # no reader found is not "no test reads it": the run must not be narrowed
        return picked, {"(the test files)": "git could not list them, so any may read the change"}
    tests = [p for p in sorted(set(listed)) if _is_test_source(p, st)]
    found, cut = READS.readers(
        READS.build(tree, [t for t in tests if t.endswith(".py")]), code,
        cap=cfg.gates.unit_tests_max_files,
    )  # fmt: skip
    found.update(_spelling_tests(tree, tests, code, skip=set(found) | set(picked)))
    sources = {t: TR.read_text_or_empty(Path(tree) / t) for t in tests}
    for test, why in NR.named(tree, code, sources, cfg.gates.unit_tests_name_max_tests).items():
        found.setdefault(test, why)
    for test, why in _outside_python(tree, listed, tests, code, st).items():
        found.setdefault(test, why)
    cap = cfg.gates.unit_tests_max_files
    for test, why in sorted(found.items()):
        if cap > 0 and len(picked) >= cap:
            cut.setdefault(test, f"{why} (over the fan-out cap)")
        else:
            picked.setdefault(test, why)
    return picked, {t: w for t, w in cut.items() if t not in picked}


_LISTS = re.compile(
    r"glob|walk|listdir|iterdir|directory_iterator|scandir|read_?dir", re.I
)  #: a directory listing
_WALKS = re.compile(rf"{_LISTS.pattern}|find\(|\bls\b", re.I)
#: A walk that starts at the root itself; a bare "." elsewhere (`git add .`) reads nothing.
_ROOT_WALK = re.compile(
    r"""(?:glob|walk|walkdir|listdir|scandir|read_?dir|readdirsync|Path)\(\s*["']\./?["']""", re.I
)


#: A root a non-Python test computes: what it lists from there cannot be read off its source.
# B-inert-cpp-source-walk: current_path and getcwd are C++ spellings of this root.
_COMPUTED_ROOT = re.compile(
    r"Getwd|__dirname|process\.cwd|current_dir|current_path|getcwd|CARGO_MANIFEST_DIR|import\.meta"
)


def _walks(text: str, path: str) -> bool:
    """Whether test source ``text`` walks a directory above ``path``: it spells that directory
    as a quoted literal and calls a listing or globbing function (any language), so it reads
    every file there without naming one; or it globs (`*.md`) or filters (`".md"`) for the changed
    file's own extension. Any listing from a root it computes counts whatever it filters: that
    root can be any directory, and running one test too many is the safe side."""
    if not _WALKS.search(text):
        return False
    if _LISTS.search(text) and _COMPUTED_ROOT.search(text):
        return True
    ext = path.rsplit(".", 1)[-1] if "." in path.rsplit("/", 1)[-1] else ""
    if ext and f"*.{ext}" in text:  # a glob for the changed file's own kind, from any root
        return True
    # a suffix filter beside a real listing (`str.find` is none)
    if (
        ext
        and _LISTS.search(text)
        and any(q + d + ext + q in text for q in "\"'" for d in ("", "."))
    ):
        return True
    parts = path.split("/")[:-1]
    dirs = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
    return bool(_ROOT_WALK.search(text)) or any(
        q + d + e in text for d in dirs for q in "\"'" for e in (q, "/")
    )


def _spelling_tests(
    tree: Path, tests: list[str], code: list[str], skip: set[str]
) -> dict[str, str]:
    """The ``tests`` (not in ``skip``) whose source spells one of the changed paths ``code``."""
    out: dict[str, str] = {}
    for test in tests:
        if test in skip:
            continue
        text = TR.read_text_or_empty(Path(tree) / test)
        hit = next((c for c in code if c != test and (_names(text, c) or _walks(text, c))), None)
        if hit is not None:
            out[test] = f"names {hit}"
    return out


def _with_readers(
    item: Item, cfg: Config, repo, paths: list[str], doc_pipeline: list[str]
) -> list[str]:
    """``doc_pipeline``, plus, once a project opts in, `unit_tests` (before `merge`) when a test READS a changed document
    (L0fcf86afa6: a docs edit broke main through a test that reads it), plus `ci` when only that
    reaches a reader, whether or not the pipeline already tests. When the item's tree cannot be
    read nothing rules a reader out: both are owed. An item already merged keeps the pipeline it
    ran, and without a ``repo`` this is a judgement of the path list alone (every caller that
    reports or enforces a pipeline passes it)."""
    if item.landed_after or repo is None or CS.settings(cfg).tier not in CS.OPTED_IN:
        return doc_pipeline
    stages = ["unit_tests", "ci"]
    tree = _item_tree(item, repo)
    if tree is not None:
        picked, cut = tests_reading(cfg, tree, paths)
        if not (picked or cut):
            return doc_pipeline
        if not _needs_ci(cfg, tree, picked, cut):
            stages = ["unit_tests"]
    at = doc_pipeline.index("merge") if "merge" in doc_pipeline else len(doc_pipeline)
    missing = [g for g in stages if g not in doc_pipeline]
    return [*doc_pipeline[:at], *missing, *doc_pipeline[at:]]


def pipeline_by_diff(
    item: Item,
    cfg: Config,
    gates: list[str],
    diff: Callable[[], list[str] | None] | None,
    doc_pipeline: list[str],
    repo=None,
) -> tuple[list[str], Callable[[], list[str] | None] | None]:
    """The pipeline an item runs given its ACTUAL diff: ``doc_pipeline`` when it changed only
    documents, the TRIVIAL tier (``gates`` minus the review + full-ci gates) when it changed
    no behavior, else ``gates``. Also returns ``diff`` read once, so the caller's later
    `applies_when` checks do not run git again. ``repo`` lets the trivial classification read
    the diff content; without it a non-document change is never trivial (it fails closed to
    ``gates``)."""
    if diff is None:
        return gates, None
    paths = diff()
    chosen = gates
    if diff_is_docs_only(item, cfg, paths, repo):
        # Documents-only is a claim about the committed DIFF alone (all its paths are docs),
        # so it does not fail closed on uncommitted work: `diff_is_trivial` below is the one
        # that checks for an untracked or dirty file beside the change, because only the
        # trivial tier skips review + whole-suite ci (rubber_duck).
        chosen = _with_readers(item, cfg, repo, list(paths or []), doc_pipeline)
    elif diff_is_trivial(item, cfg, repo, paths):
        chosen = _trivial_pipeline(gates)
    return chosen, lambda: paths
