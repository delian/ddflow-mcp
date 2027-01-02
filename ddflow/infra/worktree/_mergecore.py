"""The merge attempt itself — retried only while git reports a transient pre-merge failure
that merged nothing (``stash failed``, or an index another process holds).

The retry loop is also the one place this package calls ``time.sleep``, and it, ``git``
and ``GitResult`` are read through ``_W`` so the test-suite's ``monkeypatch.setattr(W,
"git"/"time", ...)`` sees them exactly as it did when they were module globals in one file.
"""

from __future__ import annotations

from pathlib import Path

from ...config import Config
from .. import git as G
from .. import worktree as _W
from ._merge_provenance import _merge_git_env

#: What `merge` and `remove` return to mean "refused on a precondition" as opposed to
#: "git failed". It maps to the surfaces' REFUSED (3), and naming it here — beside the
#: functions that return it — keeps the two exit vocabularies from being silently
#: conflated by whoever reads only one of them.
GIT_REFUSED = 2

#: B-merge-stash-failed-transient: a real merge into a tree with uncommitted tracked work makes
#: git run `git stash create` first; while another process holds `.git/index.lock` (another
#: agent's `git status`/`add` in the primary) that dies with `fatal: stash failed` BEFORE
#: anything is merged. The next attempt, moments later, succeeds. So the merge is attempted a
#: bounded number of times (`[worktree].stash_retries`), pausing `[worktree].stash_retry_pause_s
#: * 2**n` between them.


def _stash_failed(r: G.GitResult, tree: Path) -> bool:
    """Is this git's own `fatal: stash failed`, the pre-merge save of the dirty tree? Its whole
    answer is on stderr (with the lock explanation before it), the last line that sentence,
    NOTHING on stdout (a conflict reports there) and no indented line (git lists files
    indented, so a refusal naming files is not it, whatever a file is NAMED). Git saves state
    BEFORE it merges anything, so a merge already begun (MERGE_HEAD) is never this."""
    lines = [ln for ln in r.err.splitlines() if ln.strip()]
    if r.out.strip() or not lines or lines[-1] != "fatal: stash failed":
        return False
    if any(ln[0].isspace() for ln in lines):
        return False
    probe = _W.git(tree, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    return not probe.ok and not probe.unavailable  # "could not run" is not "no merge begun"


def _index_busy(r: G.GitResult, tree: Path) -> bool:
    """Did git stop because another process holds the index, before it merged anything? git
    refreshes the index first and says so in one of two ways. A merge already begun
    (MERGE_HEAD) is never this."""
    lines = [ln for ln in f"{r.err}\n{r.out}".splitlines() if ln.strip()]
    if not any(
        ln == "error: Unable to write index." or ln.endswith("index.lock': File exists.")
        for ln in lines
    ):
        return False
    probe = _W.git(tree, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    return not probe.ok and not probe.unavailable


def _state_deleted(r: G.GitResult) -> bool:
    """Is this git's ``fatal: Could not read from '.git/MERGE_MSG'``? Another process's commit in
    the same checkout deleted the merge's state between git staging the merge and committing it.
    The files ARE staged by then, so the merge is put back before it is tried again
    (B5fba98f087); git quotes the path, older messages do not."""
    return any(
        ln.startswith("fatal: Could not read from ") and "MERGE_" in ln for ln in r.err.splitlines()
    )


def _transient(r: G.GitResult, tree: Path) -> bool:
    """A transient pre-merge failure that merged nothing: retry the identical command."""
    return _stash_failed(r, tree) or _index_busy(r, tree)


def _overwritten(r: G.GitResult) -> bool:
    """Is this git's own refusal to merge over a locally-modified tracked file it would
    overwrite? Unlike ``fatal: stash failed`` (its pre-merge save died on a lock), this is
    the dirty tree itself refusing the merge, and the branch was never judged. Anchored to
    the refusal LINE, never the bare phrase: a conflict over a file literally NAMED
    "would be overwritten by merge" prints the phrase inside a CONFLICT line, and git does
    not start those with ``error: ``."""
    for line in (r.err or r.out).splitlines():
        if line.strip().startswith("error: ") and line.strip().endswith(
            "would be overwritten by merge:"
        ):
            return True
    return False


#: Intent-to-add entries set aside around one merge (B79ad221d27); beyond this the merge is
#: attempted as it is and git's own refusal stands.
MAX_INTENT_TO_ADD = 500


def _intent_to_add(tree: Path) -> list[str]:
    """The paths ``git add -N`` left in ``tree``'s index: new in the work tree against the
    index, which only an intent-to-add entry is (an untracked file is not listed at all)."""
    r = _W.git(tree, "diff", "--name-only", "--diff-filter=A", "-z")
    paths = [p for p in r.out.split("\0") if p] if r.ok else []
    return paths if len(paths) <= MAX_INTENT_TO_ADD else []


def _restore_intent_to_add(tree: Path, paths: list[str]) -> str:
    """Put ``paths`` back as intent-to-add entries unless the merge brought them in; "" or the
    reason some could not be restored."""
    gone = [
        p
        for p in paths
        if (tree / p).exists() and not _W.git(tree, "ls-files", "--error-unmatch", "--", p).ok
    ]
    if not gone:
        return ""
    r = _W.git(tree, "add", "-N", "--", *gone)
    return "" if r.ok else f"could not restore the intent-to-add entries {gone}: {r.err or r.out}"


def _merge_retrying_stash(tree: Path, args: list[str], cfg: Config) -> G.GitResult:
    """`_merge_attempt`, with the tree's intent-to-add entries set aside around a merge.

    git saves the dirty tree before a real merge and dies on an entry with no content
    (`Entry 'x' not uptodate ... fatal: stash failed`), which no retry clears; another agent's
    `git add -N` in the shared primary blocked every landing (B79ad221d27). The entries hold no
    content, so dropping them from the index for the attempt and re-adding them loses nothing."""
    ita = _intent_to_add(tree) if args and args[0] == "merge" else []
    if ita and not _W.git(tree, "rm", "--cached", "--quiet", "--", *ita).ok:
        ita = []
    r = _merge_attempt(tree, args, cfg)
    if ita:
        problem = _restore_intent_to_add(tree, ita)
        if problem:
            r = G.GitResult(r.code, r.out, f"{r.err or r.out}\n\n{problem}", attempted=r.attempted)
    return r


def _merge_attempt(tree: Path, args: list[str], cfg: Config) -> G.GitResult:
    """`git <args>`, retried only while git reports a transient pre-merge failure that
    merged nothing (`stash failed`, or an index another process holds). When it never clears, the
    error names the cause and says nothing was merged."""
    r = _W.git(tree, *args, env=_merge_git_env())
    tries = 1
    while not r.ok and _transient(r, tree) and tries < cfg.worktree.stash_retries:
        _W.time.sleep(cfg.worktree.stash_retry_pause_s * 2 ** (tries - 1))
        r = _W.git(tree, *args, env=_merge_git_env())
        tries += 1
    if not r.ok and _stash_failed(r, tree):
        return G.GitResult(
            r.code,
            r.out,
            f"{r.err or r.out}\n\ngit could not save the uncommitted state of {tree} before "
            f"merging, {tries} times (usually another process holding the git `index.lock` of {tree} "
            "or rewriting a tracked file as git read it); nothing was merged. Retry the merge "
            "once that process is done, or commit or move the uncommitted changes.",
            attempted=False,
        )
    if not r.ok and _index_busy(r, tree):
        return G.GitResult(
            r.code,
            r.out,
            f"{r.err or r.out}\n\nanother process held the git index of {tree}, {tries} times; "
            "nothing was merged. Retry the merge once that process is done.",
            attempted=False,
        )
    if not r.ok and _overwritten(r):
        # git names the exact files the merge would overwrite; that is a dirty tree, not a
        # judgement on the branch, so it is refused, never recorded as a failed merge.
        return G.GitResult(
            GIT_REFUSED,
            r.out,
            f"{r.err or r.out}\n\nNothing was merged (the item's branch was not judged). "
            f"They are somebody's work in {tree}: whoever made them lands them first, through an item "
            "or, for a file in [chore].globs, with `ddflow chore commit`. Then merge again.",
            attempted=False,
        )
    return r
