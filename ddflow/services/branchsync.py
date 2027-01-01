"""`ddflow sync`: merge an item's recorded base into its branch, only when that is safe.

Merge, never rebase: leases and recorded gate results name commits. The measure is
`drift.measure` against the item's recorded base (D-item-base-branch), narrowed to the
item's globs (D-drift-measure). Pin files are settled by the merge driver during the merge;
any OTHER conflict aborts the merge, so the branch is left exactly as it was.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..adapters import git as G
from ..infra import worktree as W
from . import drift as D
from . import probe as PR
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
    #: `--keep-local`: the stash holding the uncommitted work when it could NOT be put back
    #: (apply conflicted); "" when nothing was stashed or it was restored and dropped.
    kept_stash: str = ""
    #: `--keep-local`: the work is back but the stash bookkeeping is not finished (an entry
    #: left behind, or another session's entry that could not be stored back); "" when clean.
    stash_note: str = ""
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


def _unsafe(out: SyncResult, tree: Path, keep_local: bool = False) -> SyncResult | None:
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
    return None


def _stash_find(tree: Path, tag: str) -> tuple[str, str] | None:
    """(sha, ``stash@{n}``) of the stash entry named ``tag``, ("", "") when the list holds
    none, or None when ``git stash list`` itself failed: that is UNKNOWN, not "no entry"."""
    r = W.git(tree, "stash", "list", "--format=%H %gd %gs")
    if not r.ok:
        return None
    for line in r.out.splitlines():
        sha, ref, subject = [*line.split(" ", 2), "", ""][:3]
        if tag in subject or tag == sha:
            return sha, ref
    return "", ""


def _stash_find_sure(tree: Path, tag: str, tries: int = 3) -> tuple[str, str] | None:
    """`_stash_find` for an entry KNOWN to exist (just pushed, or applied): retried a bounded
    number of times while the list fails or does not show it (another session may have it out
    of the stack for an instant). None = still unknown, never "there is none"."""
    for _ in range(tries):
        found = _stash_find(tree, tag)
        if found is not None and found[0]:
            return found
    return None


def _stash_away(tree: Path, tag: str) -> str:
    """Stash tracked, staged and untracked work under ``tag``; "" when there was none,
    else the entry's sha. Never a bare stash: the stack is shared by every worktree, so the
    entry is found again BY TAG (another session may push meanwhile). RuntimeError when the
    push failed, or succeeded but the entry cannot be located (then the message names the tag)."""
    r = W.git(tree, "stash", "push", "-u", "-m", tag)
    if not r.ok:
        raise RuntimeError(r.err or r.out)
    # git saved nothing: no entry to find. Anchored: a saved stash says "Saved working
    # directory ... On <branch>: <tag>", so a tag that spells this phrase cannot match.
    if f"{r.out}\n{r.err}".strip().lower().startswith("no local changes"):
        return ""
    found = _stash_find_sure(tree, tag)  # it WAS pushed: absent = unknown
    if found is not None:
        return found[0]
    top = W.git(tree, "rev-parse", "--verify", "-q", "refs/stash")  # newest entry, if it is ours
    if top.ok and top.out:
        subj = W.git(tree, "log", "-1", "--format=%s", top.out)
        if subj.ok and tag in subj.out:
            return top.out
    raise RuntimeError(
        f"`git stash list` failed after the stash was pushed, so the entry cannot be located. "
        f"Nothing was merged. If `git stash list` shows an entry whose message contains "
        f"{tag!r}, your uncommitted work is in it: `git stash apply` that entry. "
        "If it shows none, nothing was stashed."
    )


def _stash_back(tree: Path, tag: str, sha: str) -> str:
    """Re-apply the stash ``sha`` and drop the entry named ``tag``. "" when restored, else
    why not -- the entry then stays, holding the work. A drop that could not finish (the work
    IS back) comes back as a string starting with DROP_INCOMPLETE."""
    r = W.git(tree, "stash", "apply", "--index", sha)  # staged stays staged
    if not r.ok:  # e.g. a conflict, or an index the merge made impossible: plain apply
        r = W.git(tree, "stash", "apply", sha)
    if not r.ok:
        return r.err or r.out or "git stash apply failed"
    found = _stash_find_sure(tree, tag)  # it exists: apply keeps the entry
    if found is None:
        return DROP_INCOMPLETE + (
            f"`git stash list` failed or did not show the entry {sha[:12]} ({tag}), so it was not dropped; "
            "your work is back in the tree. Drop it by hand once you have checked."
        )
    if found[1]:
        return _drop(tree, found[1], sha)
    return ""


#: prefix of `_stash_back`'s answer when the work is restored but the stash bookkeeping is not.
DROP_INCOMPLETE = "\x00drop-incomplete\x00"


def _drop(tree: Path, ref: str, sha: str) -> str:
    """Drop the stash entry ``sha``, first trying ``ref`` (where it was found). ``stash@{n}``
    shifts when another worktree pushes between lookup and drop, so what git says it dropped
    is checked every time: a stranger's entry taken by mistake is stored back under its own
    message (and that must succeed), and ours is looked up again, until ours is the one gone
    (bounded). "" when ours is gone and nothing else was lost; else DROP_INCOMPLETE + what is
    left over, by sha, so nothing is reported as done that is not."""
    for _ in range(5):
        r = W.git(tree, "stash", "drop", ref)
        if not r.ok:  # the selector went stale (an entry below it was dropped): by sha
            found = _stash_find_sure(tree, sha)
            if found is None:
                return (
                    DROP_INCOMPLETE
                    + f"`git stash list` failed or did not show entry {sha[:12]}; it may remain."
                )
            ref = found[1]
            continue
        got = re.search(r"\(([0-9a-f]{40,64})\)", r.out)
        if not got:  # cannot tell WHICH entry went: never a clean answer
            return DROP_INCOMPLETE + (
                f"`git stash drop` did not say which entry it dropped; entry {sha[:12]} ({sha}) "
                "may be gone or still in `git stash list`: check it."
            )
        if got.group(1) == sha:
            return ""
        was = W.git(tree, "log", "-1", "--format=%s", got.group(1))
        message = was.out if was.ok and was.out else "restored by ddflow sync --keep-local"
        stored = W.git(tree, "stash", "store", "-m", message, got.group(1))
        lost = (
            ""
            if stored.ok
            else f" ANOTHER SESSION'S stash entry {got.group(1)[:12]} was dropped by mistake and "
            f"could not be stored back ({(stored.err or stored.out).strip()}): "
            f"`git stash store -m 'restored' {got.group(1)}` puts it back."
        )
        found = _stash_find_sure(tree, sha)  # ours moved: by its sha now
        if found is None:
            return (
                DROP_INCOMPLETE
                + f"`git stash list` failed or did not show entry {sha[:12]}; it may remain.{lost}"
            )
        ref = found[1]
        if lost:
            return DROP_INCOMPLETE + f"entry {sha[:12]} was left in the stash.{lost}"
    return DROP_INCOMPLETE + (
        f"gave up after 5 races with other sessions' stash pushes; your work is back in the "
        f"tree, and entry {sha[:12]} ({sha}) is still in `git stash list`: drop it by hand."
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
    if (refusal := _unsafe(out, tree, keep_local)) is not None:
        return refusal
    tag = ""
    sha = ""
    if keep_local:
        tag = f"ddflow-sync-keep-local-{os.getpid()}-{time.time_ns()}"
        try:
            sha = _stash_away(tree, tag)
        except RuntimeError as e:
            return _stop(out, "refused", detail=f"could not set the uncommitted work aside: {e}")
    rebase = strategy == "rebase"
    out = _bring_base(out, tree, rep.base, rebase)
    out = _restore(out, tree, tag, sha)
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


def _restore(out: SyncResult, tree: Path, tag: str, sha: str) -> SyncResult:
    if not sha:
        return out
    if W.merging(tree) is not False:  # an abort that failed: the stash stays, untouched
        out.kept_stash = sha
        return out
    why = _stash_back(tree, tag, sha)
    if why.startswith(DROP_INCOMPLETE):
        out.stash_note = why[len(DROP_INCOMPLETE) :].strip()
        out.detail += f"\nstash left over: {out.stash_note}"
    elif why:
        out.kept_stash = sha
        out.detail += f"\nputting your uncommitted work back failed: {why.strip()}"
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
