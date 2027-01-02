"""`ddflow sync`: merge an item's recorded base into its branch, only when that is safe.

Merge, never rebase: leases and recorded gate results name commits. The measure is
`drift.measure` against the item's recorded base (D-item-base-branch), narrowed to the
item's globs (D-drift-measure). Pin files are settled by the merge driver during the merge;
any OTHER conflict aborts the merge, so the branch is left exactly as it was.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from ..adapters import git as G
from ..infra import worktree as W
from ..infra.worktree import _inway as IW
from . import drift as D
from . import probe as PR
from . import setaside as SA
from .cleanup.salvage import home
from .enforce.driftchecks import rulebooks
from .pins import pin_files

#: Why a tree that is behind by commits is still "current".
NO_CODE = (
    "none of the commits it lacks touches code (only [worktree].behind_ignore_globs paths moved)"
)


@dataclass
class SyncResult:
    base: str
    #: "current" | "behind" (--check) | "merged" | "refused" | "conflict" | "unknown"
    status: str
    behind: int | None = 0
    #: of ``behind``, the commits touching code (outside `[worktree].behind_ignore_globs`).
    code_behind: int | None = 0
    relevant: int = 0
    #: the shas the merge brought in (from `drift.measure`'s commits), newest first.
    commits: list[str] = field(default_factory=list)
    #: the sha `base` pointed at when the merge landed (the newest commit brought in).
    base_sha: str = ""
    merged_pins: list[str] = field(default_factory=list)
    conflicts: dict[str, str] = field(default_factory=dict)  # path -> who last changed it on base
    dirty: list[str] = field(default_factory=list)
    detail: str = ""
    #: False only when `git merge --abort` itself failed after a conflict.
    aborted: bool = True
    #: `--keep-local`: the folder with the uncommitted work that was NOT put back, and its files;
    #: "" and none when everything was, or nothing was set aside.
    kept_copy: str = ""
    kept_files: list[str] = field(default_factory=list)
    #: the files merged with a change of the base; ``kept_copy`` has them as they were before.
    merged_files: list[str] = field(default_factory=list)
    #: a folder or ref that could not be tidied up after the work was put back, and the next step.
    left_over: str = ""
    #: The resume-vs-restart verdict of `branchsync.merge_back` -- ``up_to_date`` |
    #: ``superseded`` | ``clean`` | ``conflicts:<n>`` | ``unavailable`` -- filled for the
    #: `--check` path, where no merge runs; "" elsewhere (the real merge names its outcome).
    merge_back: str = ""


def tree_item(st, repo: Path, tree: Path):
    """The live item whose worktree is ``tree``, or None."""
    tree = tree.resolve()
    found = [
        it
        for it in st.items.values()
        if it.worktree and not it.removed and W.load_path(repo, it.worktree).resolve() == tree
    ]
    found.sort(key=lambda it: it.terminal)  # a live item wins (drift.item_base)
    return found[0] if found else None


def _last_author(tree: Path, base: str, path: str) -> str:
    r = W.git(tree, "log", "-1", "--format=%an %h %s", base, "--", path)
    return r.out if r.ok and r.out else "unknown"


def _rebasing(tree: Path) -> bool | None:
    """Is a rebase in progress in ``tree`` (its rebase-merge / rebase-apply directory exists)?
    None when git cannot say."""
    for name in ("rebase-merge", "rebase-apply"):
        r = W.git(tree, "rev-parse", "--git-path", name)
        if not r.ok or not r.out:
            return None
        path = Path(r.out)
        if (path if path.is_absolute() else tree / path).exists():
            return True
    return False


def _unsafe(
    out: SyncResult, tree: Path, keep_local: bool = False, rebase: bool = False
) -> SyncResult | None:
    """The refusal that stops a merge before it starts, or None when the tree is safe."""
    if W.merging(tree) is not False:
        return _stop(
            out, "refused", detail="a merge is already in progress here (or git could not say)"
        )
    if _rebasing(tree) is not False:
        return _stop(
            out, "refused", detail="a rebase is already in progress here (or git could not say)"
        )
    st = G.status(tree, untracked="no")
    if st is None:
        return _stop(out, "refused", detail="git could not read the working tree status")
    if st and not keep_local:
        dirty = [e.path for e in st]
        return _stop(
            out,
            "refused",
            dirty=dirty,
            detail=(
                "uncommitted changes; commit them first, or `ddflow sync --keep-local` "
                "merges anyway and puts them back"
            ),
        )
    return None if keep_local else _would_lose(out, tree, rebase)


def _would_lose(out: SyncResult, tree: Path, rebase: bool) -> SyncResult | None:
    """The refusal when the base puts something where the tree has a file git ignores: git would
    replace the only copy and say nothing (B-sync-overwrites-ignored-files). One made between this
    look and the merge is not seen: git's --no-overwrite-ignore holds only for a fast-forward
    (B-sync-ignored-file-made-during-check)."""
    try:
        files = IW.lost_to(tree, out.base, rebase=rebase)
    except (G.GitError, OSError) as exc:
        return _stop(out, "refused", detail=f"could not tell what {out.base} would replace: {exc}")
    if not files:
        return None
    return _stop(
        out,
        "refused",
        detail=(
            f"{out.base} has something else where this tree has {IW.named(files)}, which "
            "git does not track here: it would be replaced. Move it away, or `ddflow sync --keep-local` "
            "sets it aside, merges, and says where it is"
        ),
    )


def _failed_merge(out: SyncResult, tree: Path, base: str, r) -> SyncResult:
    """Classify a merge git refused: a pre-merge refusal, or a real conflict (aborted)."""
    files = G.unmerged(tree)
    if files is None and W.merging(tree) is False:
        return _stop(out, "refused", detail=f"git could not list the conflicts: {r.err or r.out}")
    files = files or []  # unlistable but mid-merge: abort below, names unknown
    if not files and W.merging(tree) is False:
        # Git refused before it began (an untracked file the base adds, say): not a
        # conflict, and there is nothing to abort.
        return _stop(out, "refused", detail=r.err or r.out)
    aborted = W.git(tree, "merge", "--abort")
    out.conflicts = {f: _last_author(tree, base, f) for f in files}
    out.aborted = aborted.ok
    detail = r.err or r.out
    if not aborted.ok:
        detail += (
            f"\n\nAborting the merge ALSO failed ({aborted.err or aborted.out}): {tree} may be "
            f"left mid-merge; run `git -C {tree} merge --abort` by hand."
        )
    return _stop(out, "conflict", detail=detail)


def _failed_rebase(out: SyncResult, tree: Path, base: str, r) -> SyncResult:
    """A rebase git stopped: the conflicting files are named and the rebase aborted, which
    puts the branch back exactly as it was. Never resolved."""
    if _rebasing(tree) is not True:  # git refused before it began (or cannot say): nothing to abort
        return _stop(out, "refused", detail=r.err or r.out)
    files = G.unmerged(tree) or []
    aborted = W.git(tree, "rebase", "--abort")
    out.conflicts = {f: _last_author(tree, base, f) for f in files}
    out.aborted = aborted.ok
    detail = r.err or r.out
    if not aborted.ok:
        detail += (
            f"\n\nAborting the rebase ALSO failed ({aborted.err or aborted.out}): {tree} may be "
            f"left mid-rebase; run `git -C {tree} rebase --abort` by hand."
        )
    return _stop(out, "conflict" if files else "refused", detail=detail)


def sync(
    repo: Path,
    cfg,
    tree: Path,
    base: str,
    globs: list[str],
    *,
    check: bool,
    keep_local: bool = False,
    strategy: str = "merge",
) -> SyncResult:
    """Bring ``tree`` up to ``base``. ``strategy`` is "merge" (the default, and the only one
    the manual command uses: leases and recorded gates name commits) or "rebase", which
    rewrites the branch and is reached only when the user chose it (`worktree.auto_sync_strategy`)."""
    rep = D.measure(repo, tree, base, cfg=cfg, globs=globs, rulebooks=rulebooks())
    if rep.behind is None or rep.code_behind is None:
        return SyncResult(rep.base, "unknown", None, None, detail=rep.detail)
    if check:
        return _checked(rep, repo, tree, base, getattr(cfg.locks, "probe_timeout_s", 30))
    if rep.behind == 0:
        return SyncResult(rep.base, "current", 0, 0)
    if rep.code_behind == 0 and not rep.rules:
        # Only the ignored paths (the event log) moved: nothing to bring in (GM-code-behind).
        return SyncResult(rep.base, "current", rep.behind, 0, detail=NO_CODE)
    out = SyncResult(rep.base, "behind", rep.behind, rep.code_behind, len(rep.relevant))
    if (refusal := _unsafe(out, tree, keep_local, strategy == "rebase")) is not None:
        return refusal
    aside = None
    if keep_local:
        try:
            aside = SA.away(
                tree,
                rep.base,
                home(repo, cfg.worktree.salvage_dir),
                rebase=strategy == "rebase",
            )
        except SA.SetAsideError as e:
            return _stop(out, "refused", detail=f"could not set the uncommitted work aside: {e}")
    out = _restore(_bring_base(out, tree, rep.base, strategy == "rebase"), tree, aside)
    if out.status not in ("merged", "rebased"):
        return out
    out.commits = [c.sha for c in rep.commits]
    out.base_sha = rep.commits[0].sha if rep.commits else ""
    moved = {p for c in rep.commits for p in c.paths}
    out.merged_pins = sorted(
        f for f in set(pin_files(repo, cfg)) if f in moved or _inside_dir(f, moved)
    )
    return out


def _checked(rep, repo: Path, tree: Path, base: str, timeout_s: float) -> SyncResult:
    """The `--check` answer: measured, no merge, with the ``merge_back`` verdict computed ONCE,
    so the already-current branch reads ``up_to_date`` (nothing to fold) instead of the empty
    sentinel that says "never computed" (a consumer keys resume-vs-restart off it). ``check``
    broken out so `sync` stays under the complexity ratchet."""
    current = rep.behind == 0 or (rep.code_behind == 0 and not rep.rules)
    out = SyncResult(
        rep.base, "current" if current else "behind", rep.behind, rep.code_behind, len(rep.relevant)
    )
    if current:
        # "current" is "nothing in CODE to fold": the verdict is ``up_to_date``, never the
        # empty sentinel, and never a probe conflict over the ignored paths `code_behind`
        # already excluded (behind only in the event log: ``code_behind == 0``).
        out.merge_back = "up_to_date"
        out.detail = NO_CODE if rep.behind else ""
    else:
        out.merge_back = merge_back(repo, tree, base, timeout_s=timeout_s).verdict
    return out


def _bring_base(out: SyncResult, tree: Path, base: str, rebase: bool) -> SyncResult:
    """Merge (or, only when chosen, rebase) ``base`` into ``tree``. A git failure is classified a
    refusal or conflict and leaves the branch as it was; a success sets the status and returns
    the merged tree. Broken out so `sync` stays under the complexity ratchet."""
    r = W.git(tree, "rebase", base) if rebase else W.git(tree, "merge", "--no-edit", base)
    if not r.ok:
        return _failed_rebase(out, tree, base, r) if rebase else _failed_merge(out, tree, base, r)
    out.status = "rebased" if rebase else "merged"
    return out


def _restore(out: SyncResult, tree: Path, aside: SA.Aside | None) -> SyncResult:
    if aside is None:
        return out
    if W.merging(tree) is not False:  # an abort that failed: the work stays where it is safe
        out.kept_files = [f.path for f in aside.files]
    else:
        out.kept_files = SA.back(aside, tree)
        out.merged_files = sorted(aside.merged)
        out.left_over = aside.left
    if out.kept_files or out.merged_files:
        out.kept_copy = str(aside.folder)
    return out


def _stop(out: SyncResult, status: str, **kw) -> SyncResult:
    out.status = status
    for k, v in kw.items():
        setattr(out, k, v)
    return out


def _inside_dir(pin: str, paths: set[str]) -> bool:
    """A pin that names a directory (`tests/golden/__snapshots__/`) is touched by any path under it."""
    return pin.endswith("/") and any(p.startswith(pin) for p in paths)


@dataclass
class MergeBack:
    """The resume-vs-restart verdict for folding ``base`` back into a branch's ``head``.

    Computed with the cheap dry-run primitives that already exist -- the two ancestry
    questions, then the ``git merge-tree`` conflict probe -- so a parked/stalled branch is
    resumed, restarted or abandoned on an ANSWER, not on judgement (B909a5afe72). ``verdict``
    is ``up_to_date`` | ``superseded`` | ``nothing_yet`` | ``uncommitted`` | ``clean`` |
    ``conflicts:<n>`` | ``unavailable``;
    "" only when it was never asked (the caller sets it). ``unavailable`` is never a wrong
    "clean": a probe that could not run leaves the verdict unresolved so the caller decides.
    """

    verdict: str = ""
    base: str = ""
    #: merge-tree | scratch-merge | none (the probe's own `method`); none for the ancestry
    #: answers, which need no merge at all.
    method: str = ""
    detail: str = ""


def merge_back_note(verdict: str) -> str:
    """The one human sentence for a verdict (no trailing period); "" when unknown/empty."""
    if not verdict or verdict == "unavailable":
        return ""
    if verdict.startswith("conflicts:"):
        return f"merge-back {verdict}: restart it, or resolve the conflicts deliberately"
    return {
        "up_to_date": "merge-back up_to_date: the base is already in its branch",
        "superseded": "merge-back superseded: its commits are already in the base and nothing else "
        "is in its tree, so there is nothing left to merge: complete it, or abandon it if nobody "
        "works on it",
        "nothing_yet": "merge-back nothing_yet: git's log of the branch shows no commit made on it yet",
        "uncommitted": "merge-back uncommitted: its tree holds work that is in no commit; commit it "
        "first, and never abandon it as it is",
        "clean": "merge-back clean: resuming it is low-risk",
    }.get(verdict, "")


#: How git's log of a branch begins the line of a move that put work of the branch's own on it. A
#: merge, a reset and the branch's creation bring in what others committed.
_MADE = ("commit", "cherry-pick", "revert", "am")
#: A rebase, `pull --rebase` too, and the commit it went onto: where the branch then is when nothing
#: of its own was kept.
_REBASED = re.compile(r"(?:rebase|pull) (?:.* )?\(finish\): \S+ onto (\w+)")


def _own_commit(tree: Path, head: str) -> bool | None:
    """Whether ``head`` still holds a commit made on its branch, as git's log of the branch has it;
    None when there is no such log."""
    name = W.git(tree, "rev-parse", "--abbrev-ref", head)
    log = W.git(tree, "reflog", "show", "--format=%H %gs", name.out.strip()) if name.ok else None
    if log is None or not log.ok or not log.out.strip():
        return None
    for row in log.out.splitlines():
        sha, _, move = row.partition(" ")
        rebased = _REBASED.match(move)
        made = not sha.startswith(rebased[1]) if rebased else move.startswith(_MADE)
        if made and G.is_ancestor(tree, sha, head):
            return True
    return False


def _in_the_base(tree: Path, base: str, head: str) -> str:
    """What a ``head`` that ``base`` holds already is (B-sync-says-abandon-live-work): a claimed
    branch nobody committed on is one too, and `superseded` told its lane to abandon the test it had
    just written. ``uncommitted`` whenever the tree holds work, or cannot be read; ``superseded``
    only for commits made on the branch itself."""
    if W.dirty(W.Worktree(item="", path=tree, branch="", base=base)):
        return "uncommitted"
    own = _own_commit(tree, head)
    return "unavailable" if own is None else "superseded" if own else "nothing_yet"


def merge_back(
    repo: Path,
    tree: Path,
    base: str,
    head: str = "HEAD",
    timeout_s: float = 30.0,
) -> MergeBack:
    """Would the current ``base`` merge back into ``tree``'s ``head`` cleanly?

    The resume path (a parked branch folded with the main that moved on) is only safe when
    this is clean. Two `git merge-base --is-ancestor` answers settle it without a merge --
    ``base`` already in ``head`` -> ``up_to_date``, ``head`` already in ``base`` ->
    `_in_the_base` says which way -- and the conflict probe's dry run then says ``clean`` (resume
    is low-risk) vs ``conflicts:<n>`` (restart, or resolve deliberately). ``unavailable``
    when git could not say; never a guessed ``clean``.

    ``up_to_date`` and ``clean`` describe the COMMITTED ``head`` only: they read refs, not the
    working tree.
    """
    up = G.is_ancestor(tree, base, head)
    if up is True:
        return MergeBack("up_to_date", base, "none")
    sup = G.is_ancestor(tree, head, base)
    if sup is True:
        return MergeBack(_in_the_base(tree, base, head), base, "none")
    if up is None or sup is None:
        return MergeBack("unavailable", base, "none", "git could not ask merge-base --is-ancestor")
    p = PR.run(tree, head, base, timeout_s=timeout_s)
    if p.result == PR.CLEAN:
        return MergeBack("clean", base, p.method)
    if p.result == PR.CONFLICT:
        return MergeBack(f"conflicts:{len(p.paths)}", base, p.method, p.reason)
    return MergeBack("unavailable", base, p.method, p.reason)
