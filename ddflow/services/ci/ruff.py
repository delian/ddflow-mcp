"""Ruff as a merge-enforced CI concern that auto-corrects lint/format drift (DX-ci-ruff-gate).

The ci gate runs the project's pre-push stage, whose ruff hooks (`ruff check` and
`ruff format --check` in `.pre-commit-config.yaml`) fail a branch whose changed Python files
carry drift. The gate REPORTED that failure but did not FIX it, so a drifted branch merged and
the next `git push` failed (Bci-ruff-format-check-ci-lint-*). With `[ci].ruff_autofix` on
(default) a `ddflow ci run` somebody starts for the item runs `ruff check --fix` and `ruff format`
over the changed files IN THE ITEM'S OWN WORKTREE, and names each file it changed in its output, its
log and the gate evidence. The gate it recorded stays failed: the agent commits the corrections and
re-runs, so a changed file cannot reach the merge with lint drift. `ddflow gate run <id> ci` judges
a tree and writes nothing in it (Bci-lint-autofix-edits-worktree): it says what to run.

Ruff is run as `uv run ruff` when the project is a uv project with a lockfile (the pinned
venv the `repo: local` pre-commit hooks use), else the bare `ruff` on PATH -- the pinned venv
when available, so the fix formats with the version the check uses.
"""

from __future__ import annotations

import shlex
from pathlib import Path

from ...adapters import fs as FS
from ...adapters import git as G
from ...adapters import proc as P
from ...core.globs import match
from ...infra import worktree as W

#: The file suffixes ruff checks and formats, and so the only ones that can drift.
_PY = (".py", ".pyi")


def ruff_bin(tree: Path) -> list[str]:
    """The argv prefix that runs this repository's ruff, matching the `repo: local` pre-commit
    hooks: `uv run ruff` when the project is a uv project with a lockfile (the pinned venv the
    hook uses), else the bare `ruff` on PATH. [] when there is nothing either way."""
    root = Path(tree)
    if (root / "uv.lock").is_file() and FS.which("uv"):
        return ["uv", "run", "ruff"]
    if FS.which("ruff"):
        return ["ruff"]
    return []


def failing_ruff(checks) -> list[str]:
    """The ids of the failing checks that are the pre-commit ruff hooks; empty when none are.

    The hook names are ``ruff check ...`` and ``ruff format --check ...`` (with a
    ` (CI: Lint)` suffix in this repository's config), so a prefix test holds whatever label a
    project gives to its own hooks."""
    return [c.id for c in checks if not c.ok and _is_ruff(c.id)]


def _is_ruff(check_id: str) -> bool:
    return check_id.startswith("ruff check") or check_id.startswith("ruff format")


def changed_python(repo: Path, sha: str, base: str, *, own: bool = False) -> list[str]:
    """The `.py`/`.pyi` files ``sha`` changed since ``base``: the diff the ruff hooks checked.

    ``base`` is the ref the ci run merged ``sha`` with (``Result.merged_with``); empty means the
    commit itself (`sha^`), so a bare commit is still described. ``own`` is ``sha``'s own
    changes (three-dot: from the merge base), what the item itself edited, excluding the
    files ``base`` moved that a merge pulled in (B-autoformat-stages-outside-lease)."""
    base = base or f"{sha}^"
    names = G.paths(repo, "diff", "--name-only", f"{base}{'...' if own else '..'}{sha}") or []
    return [n for n in names if n.endswith(_PY)]


def _snapshot(root: Path, file: str) -> bytes | None:
    try:
        return (Path(root) / file).read_bytes()
    except OSError:
        return None


def _safe_files(root: Path, files: list[str]) -> list[str]:
    """``files`` as the paths that are ``root``'s own Python files, nothing else: an absolute
    path, a ``..`` traversal, or a name that reads as an option is never handed to ruff, which
    would edit a file outside the worktree or parse a name as a flag."""
    root = Path(root).resolve()
    kept: list[str] = []
    for f in files:
        if not f.endswith(_PY) or f.startswith("-") or Path(f).is_absolute():
            continue
        if (root / f).resolve().is_relative_to(root):
            kept.append(f)
    return kept


def auto_fix(worktree: Path, files: list[str], *, timeout_s: int = 120) -> dict:
    """Run `ruff check --fix` then `ruff format` over ``files`` in ``worktree``; the corrections.

    `check --fix` runs FIRST and `format` LAST so a fix that changes layout is left format-clean
    (ruff's own fixes are not formatter-stable). ``reformatted`` and ``fixed`` name the files
    each pass rewrote (a before/after comparison, so a pass that changed nothing is empty);
    ``output`` holds what ruff printed. ``{}`` when there is no Python file to fix;
    ``{"unavailable": ...}`` when there is no ruff to run."""
    argv = ruff_bin(worktree)
    py = _safe_files(worktree, files)
    if not argv:
        return {"unavailable": "no ruff (not a uv project and `ruff` is not on PATH)"}
    if not py:
        return {}
    out: list[str] = []
    reformatted, fixed = [], []
    for label, extra in (("fixed", ("check", "--fix")), ("reformatted", ("format",))):
        before = {f: _snapshot(worktree, f) for f in py}
        p = P.capture([*argv, *extra, "--", *py], timeout=timeout_s, cwd=worktree)
        seen = (p.stdout + p.stderr).strip()
        if seen:
            out.append(seen)
        changed = sorted(
            f for f, data in before.items() if data is not None and _snapshot(worktree, f) != data
        )
        (fixed if label == "fixed" else reformatted).extend(changed)
    return {
        "reformatted": reformatted,
        "fixed": fixed,
        "output": "\n".join(x for x in out if x),
    }


def _go_to(tree: str) -> str:
    """The `cd` into a worktree as the log stores its path, from anywhere in the repository. It
    spells no absolute path: one under another home is redacted in the record of a lane that has a
    HOME of its own, and the command must still run."""
    if Path(tree).is_absolute():
        return f"cd {shlex.quote(tree)}"
    main = "$(git rev-parse --path-format=absolute --git-common-dir)/.."
    return f'cd "{main}"/{shlex.quote(tree)}'


def on_drift(repo: Path, cfg, it, res, *, write: bool) -> dict:
    """What a failed run ``res`` of item ``it`` does about its failing ruff hooks: with ``write``
    and `[ci].ruff_autofix`, correct the item's own files in its worktree; else say how to. Either
    way a line in ``res.output`` (what the log keeps) names the files. Returns what the run's data
    says of it."""
    ruff = failing_ruff(res.checks)
    if not ruff or it is None or not getattr(it, "worktree", ""):
        return {}
    root = W.load_path(repo, it.worktree)
    if not root.is_dir():
        return {}
    # Own edits only (three-dot, B-autoformat-stages-outside-lease) AND within the item's
    # lease globs: a file ``sha`` edited outside its declared globs must not be reformatted.
    changed = changed_python(repo, res.sha, res.merged_with, own=True)
    files = _safe_files(root, [f for f in changed if any(match(f, g) for g in it.globs)])
    if not files:
        return {}
    data: dict = {}
    if not (write and cfg.ci.ruff_autofix):
        run, names = shlex.join(ruff_bin(root) or ["ruff"]), shlex.join(files)
        line = (
            f"ci changed no file. Correct the item's and commit them: "
            f"{_go_to(it.worktree)} && "
            f"{run} check --fix --exit-zero -- {names} && {run} format -- {names}"
        )
    elif why := (got := auto_fix(root, files)).get("unavailable"):
        data["corrections_unavailable"] = why
        line = f"ci changed no file: {why}"
    else:
        data["corrections"] = {"ruff": ruff, **got}
        wrote = sorted({*got["fixed"], *got["reformatted"]})
        line = (
            f"ci CHANGED {len(wrote)} file(s) in {it.worktree}: {', '.join(wrote)}. Commit them and run "
            "ci again ([ci].ruff_autofix = false: never)"
            if wrote
            else "ci changed no file: ruff cannot correct this by itself"
        )
    data["ruff_line"] = f"ruff: {line}"
    res.output = f"{res.output.rstrip()}\n\n{data['ruff_line']}\n"
    return data
