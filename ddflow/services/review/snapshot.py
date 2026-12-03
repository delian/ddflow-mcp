"""Disposable working trees and captured edits for configured command reviews."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from ...adapters.clock import DEFAULT as CLOCK
from ...infra import fsio
from ...infra import git as GIT
from ...infra import worktree as W
from .. import submodules as SM


def _review_patch(
    tree: Path, head: str, pathspec: tuple[str, ...], env: dict[str, str] | None = None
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
        *pathspec,
        binary=True,
        env=env,
    )


def _capture_review_edits(
    tree: Path, head: str, *, include_untracked: bool, exclude: tuple[str, ...]
) -> GIT.GitResult:
    """Capture one overlay, including non-ignored new files when the diff would show them."""
    pathspec = ("--", ".", *(f":(exclude){path}" for path in exclude))
    if not include_untracked:
        return _review_patch(tree, head, pathspec)
    untracked = GIT.run(tree, "ls-files", "--others", "--exclude-standard", *pathspec, z=True)
    if not untracked.ok:
        return untracked
    if not untracked.out_bytes:
        return _review_patch(tree, head, pathspec)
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
        added = GIT.run(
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


def _populate_local_submodules(source: Path, snapshot: Path, remaining: Callable[[], float]) -> str:
    """Check out registered gitlinks from the source's initialized local repositories."""
    modules = SM.detect(snapshot)
    if modules is None:
        return "Git could not list the review snapshot's submodules"
    for module in modules:
        if not (module.declared and module.gitlink):
            continue
        src, dst = source / module.path, snapshot / module.path
        if src.is_symlink() or not src.resolve().is_relative_to(source.resolve()):
            return f"{module.path}: the source submodule is not a directory within the original checkout"
        if problems := SM.problems(source, [module]):
            return problems[0].text()
        commands = (
            (
                snapshot,
                ("clone", "--local", "--no-hardlinks", "--no-checkout", "--", str(src), str(dst)),
            ),
            (dst, ("checkout", "--quiet", "--detach", module.gitlink)),
        )
        for cwd, args in commands:
            if (timeout := remaining()) <= 0:
                return f"{module.path}: timed out initializing the review snapshot"
            result = GIT.run(
                cwd,
                *args,
                timeout=timeout,
                env={"GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0"},
            )
            if not result.ok:
                return f"{module.path}: {result.err or result.out}"
        if error := _populate_local_submodules(src, dst, remaining):
            return f"{module.path}/{error}"
    return ""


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
        deadline = CLOCK.monotonic() + timeout_s
        error = _populate_local_submodules(tree, scratch.path, lambda: deadline - CLOCK.monotonic())
        if error:
            yield None, f"could not prepare submodules in the command reviewer snapshot: {error}"
            return
        yield scratch.path, ""
