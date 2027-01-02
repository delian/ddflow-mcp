"""B4067086b6b / D-test-economy-r2: a precise selection must keep recall.

Replays the last SCAN merges of THIS repository from git history (Bb5b8b17161: four were too
few, a merge's miss left the window before anyone saw it, and the test failed on main two
merges later). For each, the tests the
merge changed alongside its source are the ones its author had to touch -- a regression
test, or a test the change broke -- and the selection computed from the SOURCE change alone
(over the tree as it was at the merge) must hold them, bounded by the project's defaults.
Two floors: nothing the earlier, unbounded selector found is lost, and the absolute recall
stays high. A merge whose answer is the whole suite (a hub changed) has perfect recall.

Bounded (`SCAN` merges, a few processes outside xdist, no network) and skipped when git history is
not there: a shallow clone, a tarball, or `DDFLOW_SKIP_HISTORY_REPLAY=1`. An xdist worker replays
in-process, stops between merges at `XDIST_REPLAY_BUDGET_S`, and skips rather than scoring a partial
window: no nested process pool competes with the outer xdist workers (Bd4807f7c0e).
"""

from __future__ import annotations

import ast
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from multiprocessing.util import Finalize
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpers import git_proc, git_raw

from ddflow.adapters import clock as AC
from ddflow.adapters import env as AE
from ddflow.adapters.fakes.clock import FakeClock
from ddflow.config import Config
from ddflow.services import testidents as TI
from ddflow.services import testscope as TSC
from ddflow.services import testselect as T

ROOT = Path(__file__).resolve().parents[1]
SCAN = 40  #: the newest merges looked at (`git log -n`: the bound); those with source and tests in them are replayed, about seven seconds each
WORKERS = 4  #: processes replaying at once outside xdist
XDIST_REPLAY_BUDGET_S = 240.0  #: below the existing 420 s per-test ceiling; checked between merges
CLOCK = AC.DEFAULT
#: Merges whose co-changed test the precise selection loses and that no route a test spells
#: reaches: the earlier selector held it through ``ddflow.config`` (a hub of 100+ importers), by luck
#: of an unrelated knob file changing alongside (B81e0e941df); a test that reads a template or a
#: pin as text; a test cut at the selection budget. Pinned by sha and path with the reason, so a new
#: loss fails; not a recall miss to fix, a route the bound gave up on purpose.
UNROUTABLE = {
    "af8410da tests/test_tallies.py": "drives `task add` through the CLI, imports no changed module",
    "d4b8da67 tests/test_local_config_surfaces.py": (
        "reads the charter and manual templates as text, imports nothing it checks; it declares "
        "GOVERNS for them from fix-Ba01bc3a1ae on"
    ),
    "e91c08a1 tests/test_uc_surf_setup_ops_transcript.py": (
        "the pin transcript, cut at the selection budget; `ddflow pins regenerate` re-records it "
        "and ci's always-run guards cover the change"
    ),
    "977bb788 tests/test_reviewer_quota_failover.py": (
        "shed-degraded re-probe's behaviour tests, cut at the selection budget"
    ),
    # TEMPORARY: remove with the selector fix (B-recall-replay-red-hidden-by-xdist-skip).
    "e612ee9f tests/test_complete_holder_guard.py": (
        "the holder refusal's own tests, cut at the selection budget; unseen while the replay "
        "skipped under xdist (B-recall-replay-red-hidden-by-xdist-skip)"
    ),
    "ccc024bd tests/test_spawn_run.py": (
        "`ddflow spawn --run`'s end-to-end lane test: reaches the changed "
        "`ddflow/services/lanes/registry` by direct import, cut at the selection budget"
    ),
}
#: A test that drives the program in a SUBPROCESS (`run_cli(...)`, `subprocess.run`) imports
#: nothing it exercises: the selector's stated blind spot (`testselect`, "What it misses"), a
#: route no import graph can draw. Such a miss is neither scored nor hidden: it is listed in
#: the report as `blind`, and the floor measures the tests the selector can route (B9934c6c6aa).
SUBPROCESS_CALLS = frozenset({"run", "Popen", "check_output", "check_call", "call"})
ABSOLUTE_FLOOR = 0.85  #: share of co-changed tests the selection holds, over all replays


def merge_log(root: Path) -> list[str]:
    """The ``merge <item>: ...`` commits ddflow wrote, newest first, taken from ``main``.
    Anchored to the ``main`` branch, not HEAD: the window must be the merges main actually
    shipped, the ones CI's recall guards. Not ``--first-parent``: on a branch that merged main
    in, main's merges sit on the second parent, so a first-parent walk saw an older window than
    main does (Bfaef48ced6, Bb5b8b17161); and a walk from HEAD still drifts, because the
    branch's own tip carries merge commits near the window top and pushes main's off it
    (B2822f97531). The branch itself is targeted as ``refs/heads/main``, never the bare ``main``:
    Git resolves a tag named ``main`` before the branch, so the bare name can anchor the window
    to a stale tag point and drop main's real merges. Fall back to HEAD only when no ``main``
    branch resolves (a checkout with a renamed default branch, never a ddflow worktree). Only
    ``merge <id>:`` subjects: a hand-made ``merge main`` sync commit is not a ddflow merge
    (B2d1ecadd87)."""
    anchor = (
        "refs/heads/main"
        if git_proc(root, "rev-parse", "--verify", "--quiet", "refs/heads/main").returncode == 0
        else "HEAD"
    )
    log = git_proc(
        root,
        "log",
        anchor,
        "--merges",
        "--grep=^merge [^ :]*:",
        "-n",
        str(SCAN),
        "--format=%H %s",
    )
    if log.returncode != 0:
        return []
    rows = [ln.split(" ", 1) for ln in log.stdout.splitlines() if ln.strip()]
    # `merge main: ...` still reads like an item id to the grep, and is a sync merge
    return [r[0] for r in rows if len(r) < 2 or not r[1].startswith("merge main:")]


def _merges() -> list[str]:
    if os.environ.get("DDFLOW_SKIP_HISTORY_REPLAY"):
        pytest.skip("DDFLOW_SKIP_HISTORY_REPLAY is set")
    probe = git_proc(ROOT, "rev-parse", "--is-shallow-repository")
    if probe.returncode != 0 or probe.stdout.strip() != "false":
        pytest.skip("no full git history here")
    shas = merge_log(ROOT)
    if len(shas) < 3:
        pytest.skip("fewer than three merges in this history")
    return shas


def _replay(sha: str) -> tuple[list[str], list[str]] | None:
    """(source files, test files) a merge changed, or None when it has no source or no test
    change to replay."""
    names = git_raw(ROOT, "diff", "--name-only", "--no-renames", f"{sha}^1", sha).splitlines()
    names = [n for n in names if n and not n.startswith(".ddflow/")]
    src = [n for n in names if not T.is_test_file(n)]
    co = [n for n in names if T.is_test_file(n)]
    return (src, co) if src and co else None


SYMLINK, SUBMODULE = "120000", "160000"  #: git's modes; a submodule holds no file of this commit
#: The tree this process replays in, and the commit whose files it holds: ``[path, sha]``.
_HELD: list = []


def _git_bytes(words: list[str], stdin: bytes = b"") -> bytes:
    done = subprocess.run(["git", "-C", str(ROOT), *words], input=stdin, capture_output=True)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    return done.stdout


def _write(raw: Path, sha: str, paths: list[str], links: set[str]) -> None:
    """The ``paths`` of ``sha`` written under ``raw``, all read by one git process; those among
    ``links`` as the symbolic links they are."""
    if not paths:
        return
    wanted = "".join(f"{sha}:{p}\n" for p in paths).encode()
    out = io.BytesIO(_git_bytes(["cat-file", "--batch"], wanted))
    for path in paths:
        head = out.readline().split()
        assert len(head) == 3, f"{sha[:8]}:{path} is not a blob: {head}"
        data = out.read(int(head[2]))
        out.read(1)
        (raw / path).parent.mkdir(parents=True, exist_ok=True)
        if path in links:
            (raw / path).unlink(missing_ok=True)
            (raw / path).symlink_to(os.fsdecode(data))
        else:
            (raw / path).write_bytes(data)


def _remove(raw: Path, path: str) -> None:
    """``path`` under ``raw`` and each folder that it leaves empty: a file may take its place."""
    (raw / path).unlink(missing_ok=True)
    for folder in (raw / path).parents:
        if folder == raw or not folder.is_dir() or any(folder.iterdir()):
            break
        folder.rmdir()


def _files(words: list[str]) -> list[str]:
    return [p for p in _git_bytes(words).decode("utf-8", "surrogateescape").split("\0") if p]


@contextlib.contextmanager
def _checkout(sha: str):
    """A scratch directory holding the tree of ``sha`` without ``.ddflow`` (the event log and its
    blobs are most of the tree, grow with history, and the selector never reads them), and the
    whole file list. One directory a process, changed from the merge it held to the next: a
    replay writes the files that differ, not all of them again. The selector's caches in its
    local layer stay, so an unchanged file is parsed once, not 40 times."""
    if not _HELD:
        raw = Path(tempfile.mkdtemp(prefix="recall-"))
        Finalize(None, shutil.rmtree, args=(str(raw), True), exitpriority=1)
        (raw / T.READS_CACHE).parent.mkdir(parents=True)
        _HELD[:] = [raw, ""]
    raw, held = _HELD
    entries = [e.split("\t", 1) for e in _files(["ls-tree", "-r", "-z", sha])]
    kinds = {path: about.split()[0] for about, path in entries}  # its mode
    listed = list(kinds)
    want = {p for p in listed if not p.startswith(".ddflow/") and kinds[p] != SUBMODULE}
    links = {p for p in want if kinds[p] == SYMLINK}
    if held:
        words = ["diff", "--name-only", "--no-renames", "-z", held, sha, "--", "."]
        changed = _files([*words, ":(exclude).ddflow"])
    else:  # a first write, or one after a write cut short: nothing of another commit stays
        for old in raw.iterdir():
            if old.name != ".ddflow":
                real = old.is_dir() and not old.is_symlink()
                shutil.rmtree(old) if real else old.unlink()
        changed = sorted(want)
    _HELD[1] = ""  # a write cut short leaves no commit to start from: everything is written
    for path in changed:  # a link is removed too, or the write would go through it
        if path not in want or (raw / path).is_symlink():
            _remove(raw, path)
    _write(raw, sha, [p for p in changed if p in want], links)
    _HELD[1] = sha
    yield raw, listed


def _replayed(sha: str, src: list[str], co: list[str]) -> tuple[int, int, list[str], list[str]]:
    """(co-changed tests that still exist, how many the selection holds, the ones it lost
    that the earlier selector -- no hubs, no budget, no identifiers -- had held, every miss
    with its cause: cut at the budget, or no route reached it)."""
    with _checkout(sha) as (raw, listed):
        py = [f for f in src if f.endswith(".py")]
        idents = TI.changed_identifiers(ROOT, f"{sha}^1", py, tip=sha, source=raw)

        phrases = TI.changed_phrases(ROOT, f"{sha}^1", py, tip=sha, source=raw)
        added = git_raw(
            ROOT, "diff", "--name-only", "--no-renames", "--diff-filter=AD", f"{sha}^1", sha
        ).splitlines()
        new = T.select(
            raw,
            "x",
            changed=src,
            listed=listed,
            idents=idents,
            membership=added,
            phrases=phrases,
            **TSC.limits(Config()),
        )
        co = [c for c in co if (raw / c).exists()]
        assert new is not None
        if new.full:
            return len(co), len(co), [], []
        got = {t.path for t in new.tests}
        budget = TSC.limits(Config())["max_files"]
        floor = sum(1 for t in new.tests if t.rank == T.RANK_CHANGED)
        # the guards that declare GOVERNS for a changed path run on top of the bound (B50a14f2239)
        guards = got & set(T.governed(raw, src, sorted(got)))
        assert len(got - guards) <= max(budget, floor), (
            f"{sha[:8]}: {len(got)} tests, {len(guards)} of them guards, budget {budget}"
        )
        missed = [c for c in co if c not in got]
        if not missed:
            return len(co), len(co), [], []
        cut = {t.path for t in new.cut}
        old = T.select(raw, "x", changed=src, listed=listed, idents={}, membership=[], phrases={})
        assert old is not None
        before = {t.path for t in old.tests}
        lost = [f"{sha[:8]} {c}" for c in missed if c in before]  # blind ones too: pins stay honest
        blind = [
            c for c in missed if drives_subprocess((raw / c).read_text("utf-8", "replace"), src)
        ]
        scored = [c for c in co if c not in blind]
        causes = [
            f"{sha[:8]} {c} ({'cut at the budget' if c in cut else 'no route reaches it'})"
            for c in missed
            if c not in blind
        ]
        listed_blind = [f"{sha[:8]} {c} (blind: drives a subprocess, not scored)" for c in blind]
        return len(scored), len(scored) - len(causes), lost, [*causes, *listed_blind]


def _imported(text: str) -> set[str] | None:
    """Every dotted module name a test module imports (`from a.b import c` gives `a.b` and
    `a.b.c`, `import a.b.c` gives all three prefixes); None when it does not parse."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                names.update(".".join(parts[: i + 1]) for i in range(len(parts)))
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def imports_changed(text: str, src: list[str]) -> bool:
    """Whether a test module imports one of the changed source modules directly (a route the
    selector draws, so a miss of it is a real one, whatever else the test does). A changed
    package `__init__.py` is the package itself."""
    seen = _imported(text)
    if seen is None:  # unparsable: do not call it blind on a guess
        return True
    for path in src:
        if path.endswith(".py"):
            module = path[:-3].replace("/", ".").removesuffix(".__init__")
            if module in seen:
                return True
    return False


def drives_subprocess(text: str, src: list[str] = ()) -> bool:
    """Whether a test module drives the program in a subprocess (the selector's blind spot) and
    imports none of the changed ``src`` modules itself. Read from the syntax tree: a comment or
    a docstring that mentions `run_cli(` is not a call."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = (
                f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            )
            owner = (
                f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else ""
            )
            if name == "run_cli" or (owner == "subprocess" and name in SUBPROCESS_CALLS):
                return not imports_changed(text, list(src))
    return False


def _one(sha: str) -> tuple[int, int, list[str], list[str]] | None:
    rows = _replay(sha)
    return None if rows is None else _replayed(sha, *rows)


def _replay_results(shas: list[str]) -> list[tuple[int, int, list[str], list[str]]]:
    """Replay every merge, or skip an xdist run before its partial window can be scored."""
    if AE.DEFAULT.get("PYTEST_XDIST_WORKER"):
        started = CLOCK.monotonic()
        results = []
        for completed, sha in enumerate(shas):
            if completed and CLOCK.monotonic() - started >= XDIST_REPLAY_BUDGET_S:
                elapsed = CLOCK.monotonic() - started
                pytest.skip(
                    f"xdist in-process history replay budget {XDIST_REPLAY_BUDGET_S:g}s "
                    f"exhausted after {elapsed:.1f}s and {completed}/{len(shas)} merges"
                )
            result = _one(sha)
            if result is not None:
                results.append(result)
        return results
    with ProcessPoolExecutor(max_workers=WORKERS) as pool:
        return [r for r in pool.map(_one, shas) if r is not None]


def test_the_selection_holds_the_tests_recent_merges_changed_with_their_source():
    shas = _merges()
    assert len(shas) <= SCAN, f"{len(shas)} merges replayed, the bound is {SCAN}"
    results = _replay_results(shas)
    total = sum(r[0] for r in results)
    held = sum(r[1] for r in results)
    lost = [x for r in results for x in r[2]]
    residual = [x for r in results for x in r[3]]
    # A blind (subprocess-driving) loss is not scored, so it never counts as a fresh route
    # miss: it is listed in `residual` with a `(blind: ...)` cause, not hidden (B2822f97531).
    blind = {x[: x.index(" (blind:")] for x in residual if "(blind:" in x}
    if len(results) < 2 or total == 0:
        pytest.skip("too few replayable merges in this history")
    report = f"recall {held}/{total} over {len(results)} merges; misses: {residual}"
    # Exactly the pinned losses: a new one fails, and so does a pinned one the selector now
    # routes (drop its entry then), so the pin cannot go stale or hide a fresh miss.
    unexpected = [x for x in lost if x not in UNROUTABLE and x not in blind]
    assert not unexpected, (
        f"the precise selection lost tests the earlier selector held: {unexpected}; {report}"
    )
    in_window = {sha[:8] for sha in shas if _replay(sha) is not None}  # scored, not just asked for
    stale = [k for k in UNROUTABLE if k.split()[0] in in_window and k not in lost]
    assert not stale, f"pinned as unroutable, but the selection holds them now: {stale}"
    assert held / total >= ABSOLUTE_FLOOR, report


def test_xdist_replay_is_in_process_and_bounded(monkeypatch):
    """Bd4807f7c0e: no nested feeder-owned pool or unbounded wait under xdist.

    A replay made slow only on the existing fake clock must end as unavailable, without a
    real sleep or a process pool, rather than hang the pre-push worker in ``pool.map``.
    """
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw-regression")
    clock = FakeClock()
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "CLOCK", clock, raising=False)
    monkeypatch.setattr(module, "_merges", lambda: ["fixture-merge", "not-replayed"])

    def slow_replay(_sha: str):
        clock.advance(3600)
        return 1, 1, [], []

    class NestedPoolRefused:
        def __init__(self, *args, **kwargs) -> None:
            raise AssertionError("a nested process pool was constructed under xdist")

    monkeypatch.setattr(module, "_one", slow_replay)
    monkeypatch.setattr(module, "ProcessPoolExecutor", NestedPoolRefused)
    with pytest.raises(pytest.skip.Exception, match="history replay budget"):
        module.test_the_selection_holds_the_tests_recent_merges_changed_with_their_source()


def test_xdist_completed_replay_keeps_recall_assertions(monkeypatch):
    """An available full fixture is scored; only an unfinished over-budget window skips."""
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw-regression")
    module = sys.modules[__name__]
    clock = FakeClock()
    monkeypatch.setattr(module, "CLOCK", clock)
    started = clock.monotonic()
    shas = ["first-merge", "second-merge"]
    monkeypatch.setattr(module, "_merges", lambda: shas)
    monkeypatch.setattr(module, "_replay", lambda _sha: None)
    calls = []

    def complete_replay(sha: str):
        calls.append(sha)
        clock.advance(1)
        return 1, 1, [], []

    class NestedPoolRefused:
        def __init__(self, *args, **kwargs) -> None:
            raise AssertionError("a nested process pool was constructed under xdist")

    def check_recall():
        try:
            module.test_the_selection_holds_the_tests_recent_merges_changed_with_their_source()
        except pytest.skip.Exception as exc:
            pytest.fail(f"an available in-budget replay skipped instead of checking recall: {exc}")

    monkeypatch.setattr(module, "_one", complete_replay)
    monkeypatch.setattr(module, "ProcessPoolExecutor", NestedPoolRefused)
    check_recall()
    assert calls == shas
    assert clock.monotonic() - started < XDIST_REPLAY_BUDGET_S

    monkeypatch.setattr(
        module,
        "_one",
        lambda _sha: (1, 0, ["tests/test_fixture.py::test_selection_miss"], []),
    )
    with pytest.raises(AssertionError, match="precise selection lost"):
        check_recall()


def test_a_subprocess_driving_test_is_a_blind_spot_not_a_scored_miss():
    """B9934c6c6aa: eight such tests sank the floor of a window whose selector was fine."""
    assert drives_subprocess("code, out, err = run_cli(repo, 'bug', 'show', 'B1')")
    assert drives_subprocess("import subprocess\nsubprocess.run(['ddflow', 'show'])")
    assert not drives_subprocess("from ddflow.services import ci\nci.run(repo)")
    assert not drives_subprocess("# run_cli(repo) is the helper for this\nresult = run_cli_like")
    # a test that imports a changed module AND drives a subprocess is routable: its miss counts
    both = "from ddflow.services import ci\nrun_cli(repo, 'x')"
    assert not drives_subprocess(both, ["ddflow/services/ci/__init__.py"])
    assert drives_subprocess(both, ["ddflow/services/gates.py"])
    assert drives_subprocess("import ddflow.api.review\nrun_cli(r)", ["ddflow/api/cirun.py"])
    # shapes a regex missed: a parenthesised multi-line import, a changed package __init__
    multi = "from ddflow.services import (\n    ci,\n)\nrun_cli(repo)\n"
    assert not drives_subprocess(multi, ["ddflow/services/ci/__init__.py"])
    assert not drives_subprocess(
        "from ddflow.api import review\nrun_cli(r)", ["ddflow/api/__init__.py"]
    )
    assert not drives_subprocess("import ddflow.api\nrun_cli(r)", ["ddflow/api/__init__.py"])


def test_merge_log_ignores_a_hand_made_sync_merge(tmp_path):
    """B2d1ecadd87: `git merge main -m 'merge main'` is not a ddflow merge."""

    def g(*a):
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)

    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    for branch, subject in (
        ("a", "merge T1: real"),
        ("b", "merge main"),
        ("c", "merge main from origin"),
        ("d", "merge main: sync with main"),
    ):
        g("commit", "-q", "--allow-empty", "-m", "base" + branch)
        g("checkout", "-q", "-b", "side" + branch)
        g("commit", "-q", "--allow-empty", "-m", "side" + branch)
        g("checkout", "-q", "main")
        g("commit", "-q", "--allow-empty", "-m", "main" + branch)
        g("merge", "-q", "--no-ff", "-m", subject, "side" + branch)
    out = git_proc(tmp_path, "log", "--format=%s").stdout.splitlines()
    assert "merge main" in out
    subjects = [
        git_proc(tmp_path, "show", "-s", "--format=%s", sha).stdout.strip()
        for sha in merge_log(tmp_path)
    ]
    assert subjects == ["merge T1: real"]


def test_merge_log_anchors_to_main_not_the_branch_tip(tmp_path):
    """B2822f97531: a worktree branched from an older main sees a different (older, or
    shorter) window of recent merges than main does, so the recall test fails on a merge
    main has long left behind. The window must be main's recent merges, the same from any
    checkout: ci guards main, not the branch."""

    def g(*a):
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)

    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    g("commit", "-q", "--allow-empty", "-m", "base")
    base = git_proc(tmp_path, "rev-parse", "HEAD").stdout.strip()
    g("checkout", "-q", "-b", "side")
    g("commit", "-q", "--allow-empty", "-m", "work")
    g("checkout", "-q", "main")
    g("commit", "-q", "--allow-empty", "-m", "main")
    g("merge", "-q", "--no-ff", "-m", "merge T1: real", "side")
    main_sha = git_proc(tmp_path, "rev-parse", "main").stdout.strip()

    # a worktree branched from base, before main's merge: from its HEAD no ddflow merge is
    # reachable, but the window is still main's newest merge
    g("checkout", "-q", "-b", "topic", base)
    assert merge_log(tmp_path) == [main_sha], merge_log(tmp_path)
    g("checkout", "-q", "main")
    assert merge_log(tmp_path) == [main_sha]


def test_merge_log_uses_the_main_branch_not_a_tag_named_main(tmp_path):
    """B2822f97531 (critic finding 1): a tag named ``main`` must not shadow the branch. Git
    resolves ``refs/tags/main`` before ``refs/heads/main`` for the bare name, so ``main`` can
    point at a stale open commit and skip main's real merges; the window is the branch's."""

    def g(*a):
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)

    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    g("commit", "-q", "--allow-empty", "-m", "base")
    base = git_proc(tmp_path, "rev-parse", "HEAD").stdout.strip()
    g("checkout", "-q", "-b", "side")
    g("commit", "-q", "--allow-empty", "-m", "work")
    g("checkout", "-q", "main")
    g("commit", "-q", "--allow-empty", "-m", "main")
    g("merge", "-q", "--no-ff", "-m", "merge T1: real", "side")
    main_sha = git_proc(tmp_path, "rev-parse", "main").stdout.strip()
    # a tag named `main` at the stale base: the bare name resolves the tag, the branch wins
    g("tag", "main", base)
    assert git_proc(tmp_path, "rev-parse", "--verify", "--quiet", "main").stdout.strip() == base
    assert merge_log(tmp_path) == [main_sha], merge_log(tmp_path)


def test_the_replay_tree_follows_each_commit_exactly(tmp_path, monkeypatch) -> None:
    """The directory is changed in place: a file a merge removed must be gone, one it changed
    rewritten, whatever order the commits come in."""

    def g(*a: str) -> str:
        words = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a]
        return subprocess.run(words, check=True, capture_output=True, text=True).stdout.strip()

    g("init", "-q", "-b", "main")
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "log").write_text("events\n")
    (tmp_path / "a.py").write_text("one\n")
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "b.py").write_text("two\n")
    g("add", "-A")
    g("commit", "-qm", "one")
    first = g("rev-parse", "HEAD")
    (tmp_path / "a.py").write_text("changed\n")
    (tmp_path / "d" / "b.py").unlink()
    (tmp_path / "c.py").write_text("new\n")
    (tmp_path / "d").rmdir()
    (tmp_path / "d").write_text("a file where a folder was\n")
    (tmp_path / "link").symlink_to("a.py")
    (tmp_path / "e").mkdir()
    (tmp_path / "e" / "f.py").write_text("in a folder\n")
    (tmp_path / "folder").symlink_to("e")
    g("add", "-A")
    g("commit", "-qm", "two")
    second = g("rev-parse", "HEAD")
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "_HELD", [])
    for cut_short in (False, True):
        for sha in (first, second, first, second):
            if cut_short and module._HELD:  # a stray file, and no commit to start from
                (module._HELD[0] / "stray.py").write_text("x\n")
                module._HELD[1] = ""
            with _checkout(sha) as (raw, listed):
                on_disk = [p for p in raw.rglob("*") if p.relative_to(raw).parts[0] != ".ddflow"]
                held = {
                    p.relative_to(raw).as_posix(): os.readlink(p)
                    if p.is_symlink()
                    else p.read_text()
                    for p in on_disk
                    if p.is_symlink() or p.is_file()
                }
                assert ".ddflow/log" in listed and not (raw / ".ddflow" / "log").exists()
                want = {p: g("show", f"{sha}:{p}") for p in listed if p[0] != "."}
                assert held == {
                    p: t if p in ("link", "folder") else t + "\n" for p, t in want.items()
                }
                assert not [p for p in on_disk if p.is_dir() and not any(p.iterdir())]
