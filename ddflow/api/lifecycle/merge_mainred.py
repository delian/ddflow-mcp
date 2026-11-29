"""What `merge` does about a red working branch (DX-main-red-state).

Part of `ddflow.api.lifecycle`; the state is `services/mainwatch.py`."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from ...core import outcome as O
from ...infra import worktree as W
from ...services import changes as CH
from ...services import ci_scope as CS
from ...services import mainwatch as MW
from ...services import testreach as TR
from ...services import testselect as TS
from ..main_state import file_red
from .merge_target import _what_to_land


def _red_test_files(test_ids: Sequence[str]) -> set[str] | None:
    """The files behind red pytest node ids; None when any id cannot name a test file."""
    files: set[str] = set()
    for test_id in test_ids:
        if "::" not in test_id:
            return None
        path = test_id.split("::", 1)[0]
        if not path.endswith(".py"):
            return None
        files.add(path)
    return files or None


def _uncertain(selection: TS.Selection | None) -> bool:
    """A bounded, cut or unparsed selection is evidence of unknown reach, never of disjointness."""
    return selection is None or bool(
        selection.full or selection.unparsed or selection.cut or selection.cut_at
    )


def _import_reach(tree: Path, changed: list[str], py: list[str]) -> set[str] | None:
    """Every file importing a changed module transitively, without facade or hop cutoffs."""
    graph = TR.build(tree, py, changed)
    if graph.unparsed:
        return None
    pending = [TR.module_name(path) for path in changed if path.endswith(".py")]
    seen_modules: set[str] = set()
    seen_files: set[str] = set()
    while pending:
        module = pending.pop()
        if module in seen_modules:
            continue
        seen_modules.add(module)
        for path in graph.importers.get(module, ()):
            if path not in seen_files:
                seen_files.add(path)
                pending.append(TR.module_name(path))
    return seen_files


_DYNAMIC_ROOTS = frozenset(
    {
        "subprocess",
        "importlib",
        "runpy",
        "pkgutil",
        "multiprocessing",
        "asyncio",
        "concurrent",
        "pty",
    }
)
_DYNAMIC_CALLS = frozenset(
    {
        "__import__",
        "eval",
        "exec",
        "getattr",
        "importorskip",
        "import_module",
        "pytest.main",
        "os.system",
        "os.popen",
    }
)
_OS_PROCESS_METHODS = frozenset(
    {
        "system", "popen", "startfile", "fork", "forkpty", "posix_spawn", "posix_spawnp",
        "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe",
        "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
    }
)  # fmt: skip


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    return f"{_dotted(node.value)}.{node.attr}" if isinstance(node, ast.Attribute) else ""


def _test_roots(test_files: set[str], listed: set[str]) -> set[str]:
    roots = set(test_files)
    for test in test_files:
        roots.update(str(parent / "conftest.py") for parent in PurePosixPath(test).parents)
    return roots.intersection(listed)


def _dynamic_import(node: ast.AST) -> bool:
    if isinstance(node, ast.Import):
        return any(alias.name.split(".", 1)[0] in _DYNAMIC_ROOTS for alias in node.names)
    if not isinstance(node, ast.ImportFrom):
        return False
    module = node.module or ""
    if module.split(".", 1)[0] in _DYNAMIC_ROOTS:
        return True
    if module == "os" and any(alias.name in _OS_PROCESS_METHODS for alias in node.names):
        return True
    return module == "pytest" and any(alias.name == "main" for alias in node.names)


def _os_aliases(root: ast.Module) -> dict[str, str]:
    return {
        alias.asname or alias.name: alias.name
        for node in ast.walk(root)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "os"
    }


def _aliased_os_execution(node: ast.AST, aliases: dict[str, str]) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr in _OS_PROCESS_METHODS
        and isinstance(node.value, ast.Name)
        and aliases.get(node.value.id) == "os"
    )


def _dynamic_ast(root: ast.Module) -> bool:
    aliases = _os_aliases(root)
    for node in ast.walk(root):
        if _dynamic_import(node) or _aliased_os_execution(node, aliases):
            return True
        if isinstance(node, ast.Call):
            name = _dotted(node.func)
            if name in _DYNAMIC_CALLS or name.endswith(
                (".importorskip", ".import_module", ".run_module", ".run_path")
            ):
                return True
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and any(
            isinstance(target, ast.Name) and target.id == "pytest_plugins"
            for target in ([node.target] if isinstance(node, ast.AnnAssign) else node.targets)
        ):
            return True
    return False


def _dynamic_execution(tree: Path, test_files: set[str], listed: list[str]) -> bool:
    """Whether a red test dependency has an execution route import reach cannot resolve."""
    py = [path for path in listed if path.endswith(".py")]
    by_module = {TR.module_name(path): path for path in py}
    homes = TR._bare_homes(py)
    pending = sorted(_test_roots(test_files, set(py)))
    seen: set[str] = set()
    while pending:
        relative = pending.pop()
        if relative in seen:
            continue
        seen.add(relative)
        try:
            root = ast.parse((tree / relative).read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeError):
            return True
        if _dynamic_ast(root):
            return True
        for name in TR._imports(relative, root):
            module = TR._bare(name, relative, homes) or TR.resolve(name, set(by_module))
            if (path := by_module.get(module)) and path not in seen:
                pending.append(path)
    return False


def _source_checkout(repo: Path, tree: Path | None, branch: str) -> bool:
    """Whether ``tree`` is the checkout of ``branch`` at its current tip, never a fallback tree."""
    if tree is None:
        return False
    checked_out = W.checked_out_at(repo, branch)
    return (
        checked_out is not None
        and checked_out.resolve() == tree.resolve()
        and bool(W.rev(repo, branch))
        and W.head_sha(tree) == W.rev(repo, branch)
    )


def _proven_unrelated(
    repo: Path,
    tree: Path | None,
    cfg,
    state: MW.MainState,
    target: str,
    source_branch: str,
    source_sha: str = "",
) -> bool | None:
    """Prove disjointness on a detached snapshot of the exact commit that will land."""
    test_files = _red_test_files(state.new)
    if state.checks or test_files is None or not source_branch:
        return None
    if tree is None or not _source_checkout(repo, tree, source_branch):
        return None
    source = source_sha or source_branch
    if not source_sha:
        return _snapshot_unrelated(repo, tree, cfg, target, source, test_files)
    with W.scratch_tree(repo, source_sha, detach=True, prefix=".red-proof-", quiet=True) as scratch:
        if scratch.path is None:
            return None
        return _snapshot_unrelated(repo, scratch.path, cfg, target, source, test_files)


def _snapshot_unrelated(repo, tree, cfg, target, source, test_files):
    """Evaluate changed paths and red-test reach wholly inside an immutable source tree."""
    if not W.git(repo, "merge-base", "--is-ancestor", target, source).ok:
        return None
    changed = CH.changed_paths(repo, target, tip=source, include=("committed",), fork=True)
    if not changed or CS._infrastructure(changed):
        return None
    if test_files.intersection(changed):
        return False
    listed = TS._listed(tree)
    if listed is None:
        return None
    static_reach = _import_reach(tree, changed, [path for path in listed if path.endswith(".py")])
    if static_reach is None:
        return None
    if test_files.intersection(static_reach):
        return False
    # CI's hub/hop/budget limits are speed heuristics, not proof of disjointness. For this safety
    # decision bound work by repository size instead, and take every import, name and read route.
    breadth = max(1, len(listed))
    selection = TS.select(
        tree,
        target,
        changed=changed,
        listed=listed,
        max_files=0,
        hub_importers=0,
        max_hops=breadth,
        name_max_tests=breadth + 1,
        reads=True,
    )
    if _uncertain(selection):
        return None
    reached = {test.path for test in selection.tests}
    if test_files.intersection(reached):
        return False
    if _dynamic_execution(tree, test_files, listed):
        return None
    always = set(CS.always_tests(cfg, tree))
    return None if test_files.intersection(always) else True


def _main_red_gate(
    repo: Path,
    cfg,
    st,
    item: str,
    target: str,
    it,
    source_branch: str,
    say,
    tree: Path | None = None,
    source_sha: str = "",
) -> O.Outcome | None:
    """Apply the configured red-branch policy, with fail-closed promiscuous overlap evidence."""
    if cfg.merge.when_main_red not in MW.WHEN_MAIN_RED:
        return None
    state = MW.current(repo, cfg, st, branch=target)
    unrelated = (
        _proven_unrelated(repo, tree, cfg, state, target, source_branch, source_sha)
        if cfg.merge.when_main_red == "promiscuous" and state.red and not MW.fixes_main(state, item)
        else None
    )
    refuse, evidence = MW.merge_verdict(cfg, state, item, unrelated=unrelated)
    if evidence and say:
        say(evidence)
    return O.refused("worktree.merged", refuse, id=item, sha="", dirty=[]) if refuse else None


def _source_with_red_gate(repo, cfg, st, it, target, item, branch, called_from, say):
    """Choose the source, applying hold/warn before that read and promiscuous after it.

    Promiscuous needs the actual source branch and worktree for changed-path/test-reach evidence;
    the other policies retain their historical refusal before source inspection.
    """
    if cfg.merge.when_main_red != "promiscuous":
        held = _main_red_gate(repo, cfg, st, item, target, it, "", say)
        if held is not None:
            return held
    source = _what_to_land(repo, cfg, st, it, target, branch, called_from)
    if isinstance(source, O.Outcome):
        return source
    wt = source[0]
    source_sha = W.rev(repo, wt.branch)
    if not source_sha:
        return O.refused("worktree.merged", f"source branch {wt.branch} does not resolve", id=item)
    if cfg.merge.when_main_red != "promiscuous":
        return (*source, source_sha)
    held = _main_red_gate(
        repo, cfg, st, item, target, it, wt.branch, say, tree=wt.path, source_sha=source_sha
    )
    return held if held is not None else (*source, source_sha)


def _with_main_bug(ci_after: dict, repo: Path, cfg, agent: str) -> dict:
    """The post-merge check's answer plus the bug a red whole-suite record of main is owed:
    once while it is open, none when main is not red from a new failing id. Not asked when
    `[ci].on_merge` is off (the operator turned the post-merge watch off)."""
    if cfg.ci.on_merge == "off":
        return ci_after
    red = file_red(repo, agent=agent)
    if not red["bugs"]:
        return ci_after
    return {
        "status": "nothing to check",  # no CI command ran; the human view names the status
        **ci_after,
        "bugs": [*ci_after.get("bugs", []), *red["bugs"]],
        "fix_tasks": {**ci_after.get("fix_tasks", {}), **red["fix_tasks"]},
    }
