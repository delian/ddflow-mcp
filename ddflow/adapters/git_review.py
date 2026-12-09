"""Git operations for detached command-review snapshots."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from . import fs as _fs
from . import fsio
from . import git as G


def _review_patch(
    tree: Path, head: str, pathspec: tuple[str, ...], env: dict[str, str] | None = None
) -> G.GitResult:
    return G.run(
        tree,
        "diff",
        "--binary",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        head,
        *pathspec,
        binary=True,
        env=env,
    )


def capture_edits(
    tree: Path, head: str, *, include_untracked: bool, exclude: tuple[str, ...]
) -> G.GitResult:
    """Capture one overlay, including non-ignored new files when the diff would show them."""
    pathspec = ("--", ".", *(f":(exclude){path}" for path in exclude))
    if not include_untracked:
        return _review_patch(tree, head, pathspec)
    untracked = G.run(tree, "ls-files", "--others", "--exclude-standard", *pathspec, z=True)
    if not untracked.ok:
        return untracked
    if not untracked.out_bytes:
        return _review_patch(tree, head, pathspec)
    # Register additions in a private index so the author's next commit is unaffected.
    with fsio.scratch_dir("ddflow-review-index-") as tmp:
        index = tmp / "index"
        env = {"GIT_INDEX_FILE": str(index)}
        original = G.run(tree, "rev-parse", "--path-format=absolute", "--git-path", "index")
        if not original.ok:
            return original
        try:
            _fs.DEFAULT.copy_file(original.out, index)
        except FileNotFoundError:
            initial = G.run(tree, "read-tree", head, env=env)
            if not initial.ok:
                return initial
        except OSError as exc:
            return G.GitResult(1, "", f"could not copy the Git index: {exc}")
        added = G.run(
            tree,
            "--literal-pathspecs",
            "-c",
            "core.splitIndex=false",
            "add",
            "-N",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            env=env,
            input=untracked.out_bytes,
        )
        if not added.ok:
            return added
        return _review_patch(tree, head, pathspec, env)


def apply_edits(tree: Path, edits: bytes, *, timeout: float) -> G.GitResult:
    """Apply the captured binary overlay to a snapshot's index and working tree."""
    return G.run(tree, "apply", "--index", "--whitespace=nowarn", "-", input=edits, timeout=timeout)


def prepare_submodule(
    snapshot: Path, source: Path, dest: Path, revision: str, remaining: Callable[[], float]
) -> str | None:
    """Clone the validated local source at the gitlink revision within the remaining budget."""
    commands = (
        (
            snapshot,
            ("clone", "--local", "--no-hardlinks", "--no-checkout", "--", str(source), str(dest)),
        ),
        (dest, ("checkout", "--quiet", "--detach", revision)),
    )
    for cwd, args in commands:
        if (timeout := remaining()) <= 0:
            return "timed out initializing the review snapshot"
        result = G.run(
            cwd,
            *args,
            timeout=timeout,
            env={"GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0"},
        )
        if not result.ok:
            return result.err or result.out
    return None
