"""`merge`'s choice of what to land and its pull-request route (split out of `merge.py`).

Part of `ddflow.api.lifecycle`; `merge` imports these names, so a test that patches one patches
`merge`'s binding."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from ...core import outcome as O
from ...core.admission import new_file_globs
from ...core.schedule import path_in_glob
from ...infra import worktree as W
from ...services import changes as CH
from ...services import flow as FS
from ...services.completion.rules_notes import unlanded_branch
from ...services.enforce import SELF_MANAGED
from .claim import callers_tree
from .merge_records import _record_forced, _spend_after_land


def _what_to_land(
    repo: Path, cfg, st, it, target: str, branch: str, called_from: Path | None
) -> tuple[W.Worktree, list[str], list[str] | None] | O.Outcome:
    """(the tree and branch to land, its uncommitted files, paths outside the globs).

    An item's own worktree lands its own branch, and naming another is refused. An item
    claimed without one lands a borrowed branch (`_branch_to_land`); its tree, if the
    branch is checked out anywhere, is only inspected for uncommitted work.
    """
    if it.worktree:
        if branch and branch != it.branch:
            return O.refused(
                "worktree.merged",
                f"{it.id} has its own worktree on {it.branch!r}; it lands that branch, not "
                f"{branch!r}. Drop --branch, or land {branch!r} under the item it belongs to.",
                id=it.id,
                sha="",
                dirty=[],
            )
        # its merge outcome too: a landing that died before that is recorded by this very call
        if it.gates.get("merge") is not None and _landed_before(repo, it, it.branch, target):
            return _already_landed(it, target)
        wt = W.Worktree(
            item=it.id, path=W.load_path(repo, it.worktree), branch=it.branch, base=target
        )
        return wt, W.dirty(wt), []
    picked = _branch_to_land(repo, cfg, st, it, branch, called_from, target)
    if isinstance(picked, O.Outcome):
        return picked
    tree = W.checked_out_at(repo, picked)
    wt = W.Worktree(item=it.id, path=tree or W.repo_root(repo), branch=picked, base=target)
    dirty = W.dirty(wt) if tree is not None else []
    return wt, dirty, _outside_globs(repo, it, target, picked, cfg)


def _branch_to_land(
    repo: Path, cfg, st, it, branch: str, called_from: Path | None, target: str
) -> str | O.Outcome:
    """The branch an item claimed WITHOUT a worktree is landed from, or why none can be.

    Named with ``branch``, else the branch checked out in the linked worktree the caller
    stands in -- where an agent whose harness gave it a tree is working. The primary
    names nothing: it is usually on the target itself, and a guess there would land
    whatever it happens to be on.
    """
    if not branch:
        here, held = callers_tree(repo, cfg, st, it, called_from)
        nowhere = held or here is None or not here.branch
        if nowhere and _on_target(repo, it, target):
            # "landed" is never said of commits made on its branch since (merge cannot guess
            # that they are this item's: the branch was borrowed, so it is named again)
            if more := unlanded_branch(cfg, it, repo)[0]:
                return O.refused(
                    "worktree.merged",
                    f"{it.id} landed from {more!r}, which has commits not merged into {target} "
                    f"since. `ddflow merge {it.id} --branch {more}` lands them.",
                    id=it.id,
                    sha="",
                    dirty=[],
                )
            return _already_landed(it, target)
        if held:
            return O.refused(
                "worktree.merged",
                f"the worktree you are in belongs to {held}, not {it.id}: its branch is "
                f"{held}'s work. Name {it.id}'s branch with --branch.",
                id=it.id,
                sha="",
                dirty=[],
            )
        if here is None or not here.branch:
            return O.refused(
                "worktree.merged",
                f"{it.id} was claimed without a worktree, so it has no branch of its own. "
                f"Name the branch that holds its commits -- `ddflow merge {it.id} "
                f"--branch <branch>` -- or run merge from the worktree it was worked in.",
                id=it.id,
                sha="",
                dirty=[],
            )
        branch = here.branch
    if not W.git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").ok:
        return O.refused(
            "worktree.merged",
            f"no local branch {branch!r} to land {it.id} from.",
            id=it.id,
            sha="",
            dirty=[],
        )
    if branch == target:
        return O.refused(
            "worktree.merged",
            f"{branch!r} is the merge target itself. Name the branch {it.id} was worked "
            f"on with --branch.",
            id=it.id,
            sha="",
            dirty=[],
        )
    ahead = W.git(repo, "rev-list", "--count", f"{target}..{branch}")
    if _landed_before(repo, it, branch, target):
        return _already_landed(it, target)
    if ahead.ok and ahead.out.strip() == "0":
        return O.nothing(
            "worktree.merged",
            f"{branch!r} has nothing {target!r} lacks: nothing to merge for {it.id}.",
            id=it.id,
            sha="",
            dirty=[],
        )
    return branch


def _on_target(repo: Path, it, target: str) -> bool:
    """Is the item's recorded landing in ``target``'s history now?"""
    if not it.merged_sha:
        return False
    return W.git(repo, "merge-base", "--is-ancestor", it.merged_sha, target).ok


def _landed_before(repo: Path, it, branch: str, target: str) -> bool:
    """Has ``it`` landed on ``target``, with nothing on ``branch`` since? A squash leaves the
    branch "ahead" for good, so its tip is compared with the head that landed too."""
    if not _on_target(repo, it, target):
        return False
    return W.is_merged(repo, branch, target) or (
        bool(it.merged_head) and W.rev(repo, branch) == it.merged_head
    )


def _already_landed(it, target: str) -> O.Outcome:
    """The answer to a merge repeated after it landed (its first reply was lost, or it is run
    twice)."""
    return O.nothing(
        "worktree.merged",
        f"{it.id} is already merged into {target} as {it.merged_sha[:12]}: nothing to merge. "
        f"What is left is `ddflow complete {it.id}` (`ddflow gate status {it.id}` shows what it "
        f"still needs). To land another branch for it, name that with --branch.",
        id=it.id,
        sha=it.merged_sha,
        dirty=[],
    )


def _outside_globs(repo: Path, it, target: str, branch: str, cfg) -> list[str] | None:
    """Paths the landing changes that the item never declared; None when git could not list
    them -- "could not tell", never "none" (B4e42502034).

    A borrowed branch can carry more than this item's work -- another item's commits made
    in the same tree -- and landing that should at least not be silent. Reported, not
    refused: an item's globs are often narrower than its honest diff, and the caller named
    or stood on this branch. ddflow's own bookkeeping paths are not the item's to declare.
    """

    # -z (via git_paths): a non-ASCII name is not C-quoted into one no glob matches;
    # --no-renames: a rename lists its old path too, which the landing removes (B20dc45f4c5).
    changed = CH.changed_paths(repo, target, tip=branch, include=("committed",))
    if changed is None:
        return None
    # A new file matching `[lease] new_file_globs` (a manifest fragment) is its author's own.
    fresh: set[str] = set()
    ng = new_file_globs(cfg)
    if ng and any(path_in_glob(p, g) for p in changed for g in ng):
        added = CH.changed_paths(repo, target, tip=branch, include=("committed",), diff_filter="A")
        if added is None:
            return None
        fresh = {p for p in added if any(path_in_glob(p, g) for g in ng)}
    return [
        p
        for p in changed
        if not p.startswith(SELF_MANAGED)
        and p not in fresh
        and not any(path_in_glob(p, g) for g in it.globs)
    ]


def _open_request_outcome(  # noqa: PLR0913 -- each arg is distinct state the caller already holds
    repo: Path,
    cfg,
    log,
    it,
    wt,
    item: str,
    gates,
    forced_by,
    pending_approval: str,
    agent: str,
    *,
    borrowed: bool,
    message: str,
    model: str,
    dirty: list[str],
) -> O.Outcome:
    """The PR branch, reached only after `_override` ran the require_gates check (Bc6c07dfe52):
    opening a request past unsettled required gates is never silently skipped. A forced
    request spends the approval and records a `merge.forced` event only when the request
    actually opened (the branch head is the proposed landing, `pr sync` lands it)."""
    if borrowed:  # claimed --no-worktree
        return O.refused(
            "worktree.merged",
            f"{item} was claimed without a worktree, and a pull request is opened from "
            f"the item's own branch. Push {wt.branch!r} and open the request yourself, "
            f"or claim {item} with a worktree.",
            id=item,
            sha="",
            dirty=[],
        )
    req = _open_request(repo, cfg, log, it, message=message, model=model, dirty=dirty)
    if req.exit != 0:
        return req  # a refused/unavailable open is not an override to record
    extra: dict[str, Any] = {"awaiting_gates": list(gates.awaiting())} if gates.open else {}
    if forced_by is not None:
        if pending_approval:
            forced_by = _spend_after_land(log, cfg, item, gates, forced_by, pending_approval)
        _record_forced(log, item, W.head_sha(wt.path) or "", gates, forced_by, agent)
        extra["forced"] = True
    return replace(req, data={**req.data, **extra}) if extra else req


def _open_request(
    repo: Path, cfg, log, it, *, message: str, model: str, dirty: list[str]
) -> O.Outcome:

    op = FS.open_request(repo, cfg, log, it.id, title=message, model=model)
    data: dict[str, Any] = {
        "id": it.id,
        "sha": "",
        "base": op.base,
        "dirty": list(dirty),
        "pr": op.url,
        "number": op.number,
        "stacked_on": op.stacked_on,
        "created": op.created,
        "warnings": op.warnings,
        "review": op.ok,
    }
    if op.unavailable:
        return O.nothing("worktree.merged", op.reason, **data)
    if op.refused:
        return O.refused("worktree.merged", op.reason, **data)
    return O.ok("worktree.merged", **data)
