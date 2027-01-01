"""A recorded gate outcome must describe the branch head being merged (Bd6e420f545).

`merge` used to accept a ci gate recorded `partial` (baseline-red) at an old head while later
commits changed the code, so lint-failing code reached main. The head a gate ran at is on its
evidence: ``ran_in.head`` (command gates), ``ci_run.tested_sha`` (ci), else the head of the
recorded ``tree_sha``. The evidence is stale when that commit's tree differs from the branch
head's in a file the item itself changed; a difference only in files the item never touched
(the base moved) leaves it standing, as `stale_evidence_detail`'s ``own`` does. Evidence that
names no commit, or a commit git cannot read, is unknown, never a refusal."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from ...adapters import git as G
from ...config import Config
from ...core.model import State
from .. import logblobs as LB
from .defs import load_gates
from .evidence import (
    commit_tree_entries,
    content_id,
    head_of,
    normal_fingerprint,
    recorded_content,
)
from .reviewed_paths import REVIEWED_PATHS_FIELD
from .reviewers import reviewer_gates

#: Outcomes that claim something about a tree; skipped / unavailable / not run claim none.
_CLAIMING = ("passed", "partial")
#: What a ``rechecked=True`` landing ran again on the final head: never a review. The merge
#: queue names the gates it ran itself (no unit_tests when it was told to leave them out).
_RERUN = ("ci", "unit_tests")
#: The word in `[merge].fresh_gates` that stands for every reviewer gate the project defines.
REVIEWERS = "@reviewers"


def tested_head(evidence: object) -> str:
    """The commit a gate's evidence says it ran at, "" when it names none."""
    ran = LB.value(evidence, "ran_in")
    if isinstance(ran, dict) and ran.get("head"):
        return str(ran["head"])
    run = LB.value(evidence, "ci_run")
    if isinstance(run, dict) and run.get("tested_sha"):
        return str(run["tested_sha"])
    tree_sha = LB.value(evidence, "tree_sha")
    return head_of(normal_fingerprint(tree_sha)) if isinstance(tree_sha, str) else ""


def _git_names(repo: Path, *args: str) -> set[str] | None:
    r = G.run(repo, "diff", "--name-only", *args)
    return set(r.out.splitlines()) if r.ok else None


def _touched(repo: Path, span: str) -> set[str] | None:
    """Every path a non-merge commit of ``span`` touched, a file the item added and later removed
    or reverted included (a net diff of the span would leave it out); a merge commit's own
    resolution shows in the net diff the caller adds."""
    r = G.run(repo, "log", "--name-only", "--pretty=format:", span)
    return {n for n in r.out.splitlines() if n} if r.ok else None


def _rev(repo: Path, ref: str) -> str:
    r = G.run(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return r.out.strip() if r.ok else ""


def moved_since(repo: Path, tested: str, head: str, base: str) -> bool:
    """Did the item's own files change between ``tested`` and ``head``? False when they are
    the same commit or when git cannot tell."""
    if not tested or not head or tested == head or not _rev(repo, tested):
        return False
    changed = _git_names(repo, tested, head)
    if not changed:  # None (git could not tell) or no difference
        return False
    fork = G.run(repo, "merge-base", base, head)
    span = f"{fork.out.strip()}..{head}"
    net, touched = (_git_names(repo, span), _touched(repo, span)) if fork.ok else (None, None)
    own = None if net is None or touched is None else net | touched
    return own is not None and bool(changed & own)  # unknown ownership is never a refusal


def _same_content(repo: Path, evidence: object, head: str) -> bool:
    """Does the content the gate ran on (``source_tree``, or the ``st:`` of its tree identity) equal
    what ``head`` holds? A gate run on uncommitted edits and committed afterwards is that case."""
    tree_sha, source = LB.value(evidence, "tree_sha"), LB.value(evidence, "source_tree")
    recorded = recorded_content(
        normal_fingerprint(tree_sha) if isinstance(tree_sha, str) else "",
        source if isinstance(source, str) else "",
    )
    return bool(recorded) and recorded == content_id(commit_tree_entries(repo, head))


def _review_blocker(item_id: str, gate: str, why: str) -> str:
    return (
        f"{gate} evidence is stale: it passed on an older tree ({why}). Review the current "
        f"head with `ddflow review {item_id} --gate {gate}` (`--delta` rechecks only what "
        f"changed; a gate recorded by hand is recorded again, `ddflow gate status {item_id}` "
        f"says how), then merge ([merge].fresh_gates names the gates checked, "
        f"[merge].stale_gate_evidence = off turns the check off)."
    )


def _moved_under_run(item_id: str, gate: str, outcome: str, moved: list) -> str:
    return (
        f"{gate} evidence is stale: files changed while it ran ({', '.join(moved[:5])}), so its "
        f"{outcome} is about neither version. Re-run `ddflow gate run {item_id} {gate}` when they "
        f"hold still, then merge (a file the command rewrites itself belongs in .gitignore)."
    )


def _commit_blocker(repo: Path, item_id: str, gate: str, rec, branch: str, head: str, base: str):
    """[why] when ``rec`` ran at a commit the item's own files have moved from, else []. A
    review names the commit it was about (`reviewed_head`, `reviewed_sha`; B0a3ea4b1a4): that
    one decides, and a tree measured when it was recorded later does not make it fresh. A
    named commit git cannot read says nothing: the measured head decides."""
    ev = LB.full(rec.evidence or {})
    if moved := ev.get("changed_during_run"):
        return [_moved_under_run(item_id, gate, rec.outcome, moved)]
    named = (ev.get(k) for k in ("reviewed_head", "reviewed_sha"))
    about = next((n for n in named if isinstance(n, str) and n and _rev(repo, n)), "")
    tested = about or tested_head(rec.evidence or {})
    if not moved_since(repo, tested, head, base):
        return []
    if not about and _same_content(repo, rec.evidence, head):
        return []
    return [
        f"{gate} evidence is stale: it was recorded {rec.outcome} at {tested[:12]} but "
        f"{branch} is at {head[:12]} and the item's files changed since. Re-run "
        f"`ddflow gate run {item_id} {gate}` on the current head, then merge "
        f"([merge].fresh_gates names the gates checked, [merge].stale_gate_evidence = "
        f"off turns the check off)."
    ]


def _by_review(item_id: str, gate: str, rec, stale: Mapping[str, str]) -> list[str] | None:
    """The review rule's blockers for a passed review that recorded its files, else None (the
    commit rule decides): a partial one, one with no file list, and one the review rule could
    not compare at all (an empty reason in ``stale``)."""
    paths = LB.full(rec.evidence or {}).get(REVIEWED_PATHS_FIELD)
    if rec.outcome != "passed" or not isinstance(paths, dict) or not paths:
        return None
    if stale.get(gate) == "":
        return None
    return [_review_blocker(item_id, gate, stale[gate])] if gate in stale else []


def fresh_gates(repo: Path, cfg: Config) -> list[str]:
    """`[merge].fresh_gates` with the word `@reviewers` spelled out (B46c07428d2): every
    reviewer gate the project defines -- the built-in review gates and each gate whose
    definition declares a `reviewer` -- in the order listed. One reading for every caller."""
    defs = load_gates(repo, cfg)
    every = [*reviewer_gates(defs), *(g for g, d in defs.items() if d.reviewer)]
    named = [g for w in cfg.merge.fresh_gates for g in (every if w == REVIEWERS else (w,))]
    return list(dict.fromkeys(named))


def rerun_gates(rechecked: bool | tuple[str, ...]) -> tuple[str, ...]:
    """The gates a landing ran again itself: the ones it names, or `_RERUN` for True."""
    return _RERUN if rechecked is True else rechecked or ()


def stale_gate_blockers(
    repo: Path,
    cfg: Config,
    state: State,
    item_id: str,
    branch: str,
    base: str,
    *,
    reviews: Callable[[str], Mapping[str, str]] | None = None,
    rechecked: bool | tuple[str, ...] = False,
) -> list[str]:
    """One blocker per `[merge].fresh_gates` gate whose passed or partial outcome is not about
    ``branch``'s head. A command gate (ci, unit_tests) is judged by the commit it ran at, with
    the item's own files changed since; ``rechecked`` (a landing that just re-ran them on
    this tree: True for both, or the ones it ran) excuses those. A passed review is judged by its own rule and never by its
    commit; a partial one, or one that recorded no files, keeps the commit rule, ``rechecked``
    or not:
    ``reviews`` answers {gate: why} for the stale ones at a head (`completion.review_fresh`,
    B978b46ac45); without it a review is judged by its commit as well. The gates are
    `fresh_gates`: the list with `@reviewers` spelled out."""
    it = state.items.get(item_id)
    if it is None or not branch or cfg.merge.stale_gate_evidence != "refuse":
        return []
    head = _rev(repo, branch)
    stale = reviews(head) if reviews is not None and head else {}
    rerun = rerun_gates(rechecked)
    out = []
    for gate in fresh_gates(repo, cfg):
        rec = it.gates.get(gate)
        if rec is None or rec.outcome not in _CLAIMING:
            continue
        if reviews is not None and (verdict := _by_review(item_id, gate, rec, stale)) is not None:
            out += verdict
            continue
        if gate not in rerun:
            out += _commit_blocker(repo, item_id, gate, rec, branch, head, base)
    return out
