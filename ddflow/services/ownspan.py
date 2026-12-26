"""Which commits are an item's own change: from where its branch left the base to its head.

`docsonly` judges that span to say whether a change can alter behaviour. Every doubt is an empty
answer, and the change is then judged as code."""

from __future__ import annotations

from pathlib import Path

from ..adapters import git as GIT
from ..core.bookkeeping import is_log_layer
from ..core.model import Item
from ..infra import worktree as W


def _merged_side_work(tree: Path, start: str, base: str, head: str) -> bool:
    """Whether the branch merged anything but the base since ``start``: work of a side branch is
    the item's too, and the base may hold it already under a merge of its own. True when git
    cannot answer."""
    merges = W.git(tree, "rev-list", "--first-parent", "--merges", "--parents", head, f"^{start}")
    if not merges.ok:
        return True
    joined = {p for line in merges.out.splitlines() for p in line.split()[2:]}
    if not joined:
        return False
    mainline = W.git(tree, "rev-list", "--first-parent", base, f"^{start}")
    return not mainline.ok or not joined <= set(mainline.out.split())


def _fork(tree: Path, start: str, base: str, head: str) -> str:
    """Where the change that ends at ``head`` leaves ``base``, given that the item's work began at
    ``start``; "" when part of it is on the base, when it holds work of a side branch, when there
    is no change and when git cannot answer. After a sync that is the synced base: a line both
    sides wrote is then the base's, reviewed there, before the merge and after it alike (one rule,
    operator Q01ea505abb)."""
    own = ("rev-list", "--first-parent", "--count", head, f"^{start}")
    every, left = W.git(tree, *own), W.git(tree, *own, f"^{base}")
    if not (every.ok and left.ok and every.out == left.out):
        return ""  # part of it is on the base unrecorded: what is left is not the whole change
    if _merged_side_work(tree, start, base, head):
        return ""
    tip, fork = W.git(tree, "rev-parse", head), W.git(tree, "merge-base", base, head)
    if not (tip.ok and fork.ok) or fork.out == tip.out:
        return ""
    # a base whose history was rewritten since shares only an older commit, which is not the start
    since = W.git(tree, "merge-base", "--is-ancestor", start, fork.out)
    return fork.out if since.ok else ""


def own_fork(item: Item, tree: Path, base: str) -> str:
    """The commit this unlanded item's own change starts from in ``tree`` (fork..HEAD is that
    change), or "" when the tree cannot show it. Judged against the tip of the base instead, a
    change that is on the base by then read as unchanged, however it got there (B42815fb116). ""
    too in the primary checkout on a branch other than the item's."""
    if not item.worktree:
        branch = W.git(tree, "rev-parse", "--abbrev-ref", "HEAD")
        if not (branch.ok and item.branch and branch.out == item.branch):
            return ""
    if not item.base_sha:  # an adopted or imported tree: where its work began is not on record
        return ""
    return _fork(tree, item.base_sha, base, "HEAD")


def _left_base(repo: Path, base: str, head: str) -> str:
    """Where a branch with no recorded start left ``base``, or "": the commit they share, when it is
    one of the base's own line. A shared commit that a merge brought in is the branch's work, landed
    before; one that was fast-forwarded cannot be told from the base's own."""
    shared = W.git(repo, "merge-base", base, head)
    if not (shared.ok and shared.out):
        return ""
    line = W.git(repo, "rev-list", "--first-parent", base)
    return shared.out if line.ok and shared.out in line.out.split() else ""


def branch_paths(item: Item, repo: Path) -> list[str] | None:
    """Every path the landed item's own commits changed, also those the base held already, which the
    landed range cannot show: the branch `ddflow merge` recorded, or for a landing recorded by hand
    the item's branch. [] when the item never had one of its own, or is done (it was judged then);
    None when the branch is gone, holds work of a side branch, or git cannot answer. An adopted tree
    has no start on record: its branch is read from where it left the base (`_left_base`)."""
    if not item.landed_before or item.state == "done":
        return []
    branch = item.branch if item.branch != (item.base or W.default_branch(repo)) else ""
    if not (item.merged_head or branch):
        return []
    head = item.merged_head or W.rev(repo, branch)
    if not head:
        return None
    start = item.base_sha or _left_base(repo, item.landed_before, head)
    if not start:
        return None
    if _merged_side_work(repo, start, item.landed_before, head):
        return None
    # of a merge commit, the files that differ from both sides: what was written while merging
    only = ("--first-parent", "--diff-merges=combined", "--no-renames", "--format=")
    found = GIT.paths(repo, "log", *only, "--name-only", head, f"^{start}")
    return None if found is None else sorted({p for p in found if p and not is_log_layer(p)})


def landed_spans(item: Item, repo: Path, paths: list[str]) -> list[tuple[str, str, list[str]]]:
    """The (old, new, paths) spans that together are what a landed item changed: the branch
    `ddflow merge` landed, judged as before the merge, and what the landing did to the base. The
    second alone would hide logic the base had already; the first alone, what was added while
    merging. [] when either is not known: a landing recorded by hand, one restricted to some paths,
    a pull request (Bd277483c2f)."""
    head, before, after = item.merged_head, item.landed_before, item.landed_after
    if not (head and before and after and item.base_sha) or item.landed_paths:
        return []
    # the branch itself is no ancestor of a squashed landing; one record of ddflow's names all three
    if not W.git(repo, "merge-base", "--is-ancestor", before, after).ok:
        return []
    fork = _fork(repo, item.base_sha, before, head)
    own = GIT.paths(repo, "diff", "--name-only", "--no-renames", fork, head) if fork else None
    own = [p for p in own or () if not is_log_layer(p)]
    return [(fork, head, own), (before, after, paths)] if own else []
