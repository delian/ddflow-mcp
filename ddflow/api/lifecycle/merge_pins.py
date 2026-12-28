"""`[merge].unapproved_pins`: a behavioural pin nobody approved does not land (Bb63b008bba).

Part of `ddflow.api.lifecycle`: the refusal of a merge, and the unmet condition of a completion
whose branch was landed by hand. What counts as approved is `services.pins_cover`'s."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

from ...core import outcome as O
from ...infra import worktree as W
from ...services import pins_cover as PC
from ...services.gates.evidence import head_of, normal_fingerprint
from ...services.pins import load_recipes
from .merge_landing import _stranded_or_refusal
from .merge_tree_guards import _before_landing

#: Files named in one refusal; the rest are counted.
_SHOWN = 8


def _commands(found: list[PC.Unapproved]) -> str:
    names = list(dict.fromkeys(u.recipe for u in found if u.recipe))
    runs = [
        f"`ddflow pins regenerate --only {shlex.quote(n)} --approval request`"
        for n in names[:_SHOWN]
    ]
    more = f" (and for {len(names) - _SHOWN} more recipe(s))" if len(names) > _SHOWN else ""
    return " and ".join(runs) + more


def _why(repo: Path, cfg: Any, log: Any, base: str, tip: str, branch: str) -> str:
    """What is wrong with ``branch``'s (at ``tip``) behavioural pins and the approved command, or ""."""
    try:
        found = PC.unapproved(repo, cfg, base, tip, log.read_all, branch=branch)
    except (PC.CannotTell, OSError) as exc:
        return (
            f"could not verify that the behavioural pins of {branch} were approved: {exc}. Fix "
            "what stops it and run this again"
        )
    if not found:
        return ""
    files = "; ".join(f"{PC.named(u.path)} (commit {u.commit[:12]})" for u in found[:_SHOWN]) + (
        f"; {len(found) - _SHOWN} more" if len(found) > _SHOWN else ""
    )
    how = (
        f"In the item's worktree run {run} (a person: without `--approval`); the request shows "
        "the change, and its approval, or that person's run, puts exactly this content on record"
        if (run := _commands(found))
        else ""
    )
    lost = (
        "A file no recipe of the branch owns needs its recipe back in "
        f"{cfg.pins.recipes_file} first, then `ddflow pins regenerate --only NAME --approval "
        "request`"
        if any(not u.recipe for u in found)
        else ""
    )
    return (
        f"behavioural pin file(s) changed on {branch} with no approval on record for their "
        f"content: {files}. A test run that rewrites them (DDFLOW_UPDATE_GOLDEN=1, pytest "
        f"--snapshot-update) or an edit by hand asks nobody. {'. '.join(filter(None, [how, lost]))}"
    )


def unapproved_pins(
    repo: Path, cfg: Any, log: Any, wt: Any, item: str, say: Any, head: str = ""
) -> Any:
    """The refusal of a landing (or of a request to land) that carries one, else None: of the
    commit ``head``, else of the branch."""
    why = _why(repo, cfg, log, wt.base, head or wt.branch, wt.branch)
    if not why:
        return None
    if cfg.merge.unapproved_pins == "warn":
        if say:
            say(f"merging all the same ([merge].unapproved_pins = warn): {why}")
        return None
    return O.refused(
        "worktree.merged",
        f"cannot merge {item}: {why}. Commit, then merge again; nothing was merged.",
        id=item,
        sha="",
        dirty=[],
    )


def landable(  # noqa: PLR0913, PLR0917 -- the landing's own facts, passed through
    repo, cfg, log, st, it, wt, dirty, item, allow_dirty, allow_empty, say
) -> tuple[bool, Any]:
    """``(stranded, refusal)`` of `_stranded_or_refusal`, and then the pins of what would land."""
    stranded, refusal = _stranded_or_refusal(
        repo, cfg, st, it, wt, dirty, item, allow_dirty, allow_empty
    )
    if refusal is None:  # never `or`: a refused Outcome is falsy
        refusal = unapproved_pins(repo, cfg, log, wt, item, say)
    return stranded, refusal


def before_landing(repo, cfg, log, st, it, item, wt, head, refreshed, say) -> tuple[Any, Any, str]:
    """`_before_landing` of the commit ``head`` that will land, once its pins were judged again:
    a document the merge itself refreshed may be one."""
    # `warn` said what the branch holds already; a refresh may have added to it
    refusal = unapproved_pins(repo, cfg, log, wt, item, say if refreshed else None, head)
    if refusal is not None:
        return None, refusal, ""
    return _before_landing(repo, cfg, log, st, it, item, wt.base, head, say)


def _landed_tips(repo: Path, it: Any, base: str) -> list[str]:
    """What landed: the head the forge merged, never what the branch became since; for a branch
    landed by hand the branch, and the last commit a gate ran on when a merge commit of ``base``
    brought it (the branch may be gone, or have moved). [] when nothing here says."""
    if _by_forge(it):
        return [it.pr.head_sha] if it.pr.head_sha and W.rev(repo, it.pr.head_sha) else []
    ran = sorted((r for r in it.gates.values() if r and r.evidence), key=lambda r: r.at)
    heads = [head_of(normal_fingerprint(r.evidence.get("tree_sha", "") or "")) for r in ran]
    last = next((h for h in reversed(heads) if h), "")
    tips = [it.branch] if W.branch_exists(repo, it.branch) else []
    return [*tips, last] if last and _brought(repo, base, last) else tips


def _brought(repo: Path, base: str, commit: str) -> bool:
    try:
        return bool(PC.merged_with(repo, base, commit)[1])
    except PC.CannotTell:
        return False


def _gone(repo: Path, cfg: Any, it: Any) -> str:
    """Why a branch whose commits are not here could not be judged, "" when the project has no
    behavioural pin to ask about."""
    try:
        recipes = PC.behavioural(cfg, load_recipes(repo, cfg))
    except ValueError:
        recipes = [None]
    if not recipes:
        return ""
    head = it.pr.head_sha if _by_forge(it) else ""
    what = (
        f"the merged head {head} is not in this clone"
        if head
        else ("nothing here shows which commits landed")
    )
    if head:
        how = f"`git fetch {cfg.flow.remote} {head}`"
    elif _by_forge(it):
        how = "`ddflow pr sync` records the head the forge merged"
    else:
        how = f"`git branch {it.branch} <its last commit>` brings it back"
    return (
        f"could not verify that the behavioural pins of {it.branch} were approved: {what}. {how}; "
        "then run this again"
    )


def _by_forge(it: Any) -> bool:
    return bool(it.pr and it.pr.state == "merged")


def _base_of(repo: Path, cfg: Any, it: Any) -> str:
    base = it.base if it.base and W.rev(repo, it.base) else ""
    return base or cfg.worktree.base_ref or W.default_branch(repo)


def _landed_on(repo: Path, tip: str, base: str) -> str:
    """What ``tip`` is judged against. One that is no ancestor of its base was squashed or
    picked onto it (by the forge or by hand) or has not landed: it is judged against what it last
    took from the base, which may hold its pins already."""
    if W.is_merged(repo, tip, base):
        return base
    fork = W.git(repo, "merge-base", base, tip)
    return fork.out.strip() if fork.ok else base


def landed_unapproved(repo: Path, cfg: Any, log: Any, it: Any, v: Any, umbrella: Any) -> None:
    """Add to the completion verdict ``v`` what is wrong with the pins of a branch that did not
    go through `ddflow merge` (which checks this itself)."""
    if umbrella or it.kind == "phase" or not it.branch or it.merged_sha or it.promote_to:
        return
    base = _base_of(repo, cfg, it)
    tips = _landed_tips(repo, it, base)
    said = [_why(repo, cfg, log, _landed_on(repo, t, base), t, it.branch) for t in tips]
    why = next(filter(None, said), "") if tips else _gone(repo, cfg, it)
    if why:
        (v.warnings if cfg.merge.unapproved_pins == "warn" else v.blockers).append(why)
