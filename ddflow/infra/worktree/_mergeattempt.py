"""One recorded merge attempt and the settling of a failed one (split from `_merge`)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from ...config import Config
from .. import fsio
from .. import git as G
from .. import worktree as _W
from . import _mergeleft as LEFT
from ._merge_provenance import _merge_attempt_args, _new_merge_attempt, _observe_merge_attempt
from ._merge_provenance import _put_back as _put_back_joined
from ._mergecore import GIT_REFUSED, _merge_retrying_stash, _overwritten

#: How many paths or problems a refused merge names before summarising the rest.
_NAMED = 10


def _attempt(
    tree: Path, args: list[str], cfg: Config, source: str, start: str, squash: bool
) -> tuple[G.GitResult, object]:
    """One recorded run of git's merge: its result, and how to recognise what it leaves."""
    token = _new_merge_attempt()
    try:
        begun = LEFT.begin(tree, token, source, start)
    except LEFT.CannotRecord as exc:
        refused = G.GitResult(
            GIT_REFUSED,
            "",
            f"the merge was not started in {tree}: {exc}, so a failure could not be undone. "
            "Nothing was merged. Run the merge again.",
            attempted=False,
        )
        return refused, _observe_merge_attempt(tree, token, source, squash=squash)
    r = _merge_retrying_stash(tree, _merge_attempt_args(args, token), cfg)
    return r, replace(_observe_merge_attempt(tree, token, source, squash=squash), begun=begun)


def _put_back(tree: Path, source: str, start: str, *, provenance: object):
    """``(paths, problems)``: by the attempt's own markers, or by its record when they are gone."""
    begun = getattr(provenance, "begun", None)
    if begun is not None and provenance.error:
        return LEFT.put_back(tree, begun)
    return _put_back_joined(tree, source, start, provenance=provenance)


def _put_back_failed(tree: Path, r: G.GitResult, problems: list[str]) -> G.GitResult:
    kept = "; ".join(problems[:_NAMED])
    return G.GitResult(
        GIT_REFUSED,
        r.out,
        f"{r.err or r.out}\n\nPer-path put-back preserved unresolved state ({kept}). "
        f"Whole-tree abort was NOT run: it could discard that state. {tree} is left "
        "mid-merge for a person; the protected paths and MERGE_HEAD are untouched.",
    )


def _recorded_without_files(tree: Path, source: str, start: str) -> G.GitResult | None:
    """A refusal when a commit made while this merge ran took ``source`` as a parent but not all
    its files (Bf355bd43db): git would answer "Already up to date" and the work would be lost. A
    peer that landed the same branch whole is no such commit."""
    if _W.git(tree, "merge-base", "--is-ancestor", source, start).ok:
        return None
    if not _W.git(tree, "merge-base", "--is-ancestor", source, "HEAD").ok:
        return None
    missing = LEFT.missing_from_head(tree, source, start)
    if missing == []:
        return None
    what = (
        f"without {len(missing)} of its files as this merge writes them "
        f"({LEFT._named(missing, ', ')})"
        if missing
        else "and git could not say whether its files are there"
    )
    return G.GitResult(
        GIT_REFUSED,
        "",
        f"{_W.git(tree, 'rev-parse', '--short=12', 'HEAD').out}, committed in {tree} while this "
        f"merge ran, records {source} as merged {what}. git now takes it for merged. The files "
        f"are safe on {source}: compare them (`git -C {tree} diff HEAD {source}`), and do not "
        "complete the item until they are on the target; what is missing has to be committed "
        "again on a new branch.",
        attempted=False,
    )


def _markers_gone(tree: Path, provenance: object) -> bool:
    """Did this attempt fail without the markers that would name it as its own?"""
    if not getattr(provenance, "error", "") or getattr(provenance, "begun", None) is None:
        return False
    return LEFT._undisturbed(tree, provenance.begun)


def _settle_unmarked(
    tree: Path, source: str, r: G.GitResult, start: str, provenance: object
) -> G.GitResult:
    """The result of a failed attempt whose markers are gone, its files put back."""
    if _overwritten(r):
        said = LEFT.offer(tree, source)
        return replace(r, err=f"{r.err or r.out}\n\n{said}") if said else r
    paths, problems = _put_back(tree, source, start, provenance=provenance)
    if problems:
        return _put_back_failed(tree, r, problems)
    if not paths:
        return r
    swallowed = _recorded_without_files(tree, source, start)
    return swallowed or G.GitResult(
        GIT_REFUSED,
        r.out,
        f"{r.err or r.out}\n\nThe {len(paths)} file(s) this merge had written were put back; "
        f"{tree} is as it was, every other uncommitted change kept. Run the merge again.",
        attempted=False,
    )


def _observe(tree: Path, token: str, source: str, earlier: object) -> object:
    """The attempt's state once its ``MERGE_HEAD`` was dropped for a one-parent commit."""
    seen = _observe_merge_attempt(tree, token, source, squash=True)
    return replace(seen, begun=getattr(earlier, "begun", None))


def _squash_put_back(tree: Path, source: str, why: str, start: str, provenance: object) -> str:
    """What a failed squash commit left, once its joined attempt's paths were put back."""
    paths, problems = _put_back(tree, source, start, provenance=provenance)
    if not problems:
        return (
            f"{why}; its {len(paths)} path(s) were put back one by one; {tree} is as it was, "
            "every other uncommitted change kept."
        )
    return (
        f"{why}; putting back its paths failed ({'; '.join(problems[:_NAMED])}): "
        f"{tree} still holds them. Inspect `git -C {tree} status`; no automatic reset or "
        "commit is authorized until the actual owner concludes or abandons its merge."
    )


def _merge_open_refusal(tree: Path, r: G.GitResult) -> G.GitResult | None:
    """Do not report a clean put-back when another merge is open or ownership is unknown."""
    now = _W.merging(tree)
    if now is False:
        return None
    state = "another merge is open" if now else "git could not prove no other merge is open"
    return G.GitResult(
        GIT_REFUSED,
        r.out,
        f"{r.err or r.out}\n\nAfter put-back, {state}. Whole-tree abort was NOT run: "
        f"it could discard that other merge's index, resolutions, or paths. "
        f"Leave {tree} to its owner; inspect `git -C {tree} status`.",
    )


def _throwaway_prefix(target: str) -> str:
    """How the temporary worktree is named in which a branch no checkout holds is merged into."""
    return f".merge-{_W.safe_name(target)}-"


def _clear_own_throwaway(root: Path, wt_root: Path, where: Path, target: str) -> bool:
    """Remove the temporary worktree a killed merge into ``target`` left: it keeps the branch
    checked out, so every later merge into it would be refused. Only ddflow makes one of that
    name, only while it holds this repository's merge lock, and the lock is ours now. True when
    there was one; its directory holds nothing but the checkout of ``target``."""
    if where.parent.resolve() != wt_root or not where.name.startswith(_throwaway_prefix(target)):
        return False
    _W.git(root, "worktree", "remove", "--force", "--force", str(where))
    fsio.rmtree(where)  # before the prune, which drops only what has no directory any more
    _W.git(root, "worktree", "prune")
    return True
