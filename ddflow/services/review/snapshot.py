"""Disposable working trees and captured edits for configured command reviews."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from ...adapters import git_review as REVIEW_GIT
from ...adapters.clock import DEFAULT as CLOCK
from ...infra import git as GIT
from ...infra import worktree as W
from .. import submodules as SM

_capture_review_edits = REVIEW_GIT.capture_edits

#: What git keeps in a tree while it writes it: a merge changes the files under the index lock before
#: HEAD moves, and one that stopped (a conflict, a hook) leaves its MERGE_HEAD.
_AT_WORK = ("index.lock", "MERGE_HEAD")


def being_written(tree: Path) -> bool:
    """Is git in the middle of a merge or a commit in ``tree``: its files are not those of its HEAD?"""
    found = GIT.run(tree, "rev-parse", "--path-format=absolute", *(
        arg for name in _AT_WORK for arg in ("--git-path", name)
    ))  # fmt: skip
    return found.ok and any(Path(at).exists() for at in found.out.splitlines())


def pause(seconds: float) -> None:
    """Give the merge or commit under way in the reviewed tree time to end."""
    CLOCK.sleep(seconds)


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
        error = REVIEW_GIT.prepare_submodule(snapshot, src, dst, module.gitlink, remaining)
        if error is not None:
            return f"{module.path}: {error}"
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
            applied = REVIEW_GIT.apply_edits(scratch.path, edits.out_bytes, timeout=timeout_s)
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
