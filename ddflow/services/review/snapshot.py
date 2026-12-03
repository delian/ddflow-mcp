"""Disposable working trees and captured edits for configured command reviews."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ...infra import fsio
from ...infra import git as GIT
from ...infra import worktree as W


def _review_patch(
    tree: Path, head: str, exclude: tuple[str, ...], env: dict[str, str] | None = None
) -> GIT.GitResult:
    return GIT.run(
        tree,
        "diff",
        "--binary",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        head,
        "--",
        ".",
        *(f":(exclude){path}" for path in exclude),
        binary=True,
        env=env,
    )


def _capture_review_edits(
    tree: Path, head: str, *, include_untracked: bool, exclude: tuple[str, ...]
) -> GIT.GitResult:
    """Capture one overlay, including non-ignored new files when the diff would show them."""
    untracked = W.untracked_files(tree, exclude) if include_untracked else []
    if not untracked:
        return _review_patch(tree, head, exclude)
    # Register additions in a private index so the author's next commit is unaffected.
    with fsio.scratch_dir("ddflow-review-index-") as tmp:
        index = tmp / "index"
        env = {"GIT_INDEX_FILE": str(index)}
        original = GIT.run(tree, "rev-parse", "--path-format=absolute", "--git-path", "index")
        if not original.ok:
            return original
        try:
            fsio.copy_file(original.out, index)
        except FileNotFoundError:
            initial = GIT.run(tree, "read-tree", head, env=env)
            if not initial.ok:
                return initial
        except OSError as exc:
            return GIT.GitResult(1, "", f"could not copy the Git index: {exc}")
        paths = b"".join(os.fsencode(path) + b"\0" for path in untracked)
        added = GIT.run(
            tree,
            "-c",
            "core.splitIndex=false",
            "add",
            "-N",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            env=env,
            input=paths,
        )
        if not added.ok:
            return added
        return _review_patch(tree, head, exclude, env)


@contextmanager
def _reviewer_snapshot(
    tree: Path, head: str, edits: GIT.GitResult | None, timeout_s: float
) -> Iterator[tuple[Path | None, str]]:
    """Provide a fresh detached tree with the recorded head and tracked edits under review."""
    if not head:
        yield None, "could not resolve the reviewed commit for the command reviewer"
        return
    if edits is not None and not edits.ok:
        yield (
            None,
            f"could not capture tracked edits for the command reviewer: {edits.err or edits.out}",
        )
        return
    with W.scratch_tree(
        tree, head, detach=True, quiet=True, prefix="ddflow-review-", deadline_s=timeout_s
    ) as scratch:
        if scratch.path is None:
            yield None, f"could not create the command reviewer snapshot: {scratch.error}"
            return
        if edits is not None and edits.out_bytes:
            applied = GIT.run(
                scratch.path,
                "apply",
                "--index",
                "--whitespace=nowarn",
                "-",
                input=edits.out_bytes,
                timeout=timeout_s,
            )
            if not applied.ok:
                yield (
                    None,
                    f"could not apply tracked edits to the command reviewer snapshot: {applied.err or applied.out}",
                )
                return
        yield scratch.path, ""
