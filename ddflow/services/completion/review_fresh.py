"""Is a passed review still about the head `ddflow merge` is about to land (B978b46ac45)?

The answer is `complete`'s own: the note it prints as "passed on a different tree"
(`stale_evidence_detail` narrowed by `refine_stale_notes`: the files the round reviewed or the
item changes differ, wording and tests answering a finding aside, a review kept under
`[locks].review_reuse` aside). One difference, for the merge only (B4b94cc1dc6): a file under
`[lease].shared_globs` that no commit of the item's own touched since the round is main's
change arriving by a sync, not new work of the item, so it stales nothing here."""

from __future__ import annotations

import glob as _glob
from pathlib import Path

from ...adapters import git as GIT
from ...config import Config
from ...core.admission import is_shared
from ...core.model import Item, State
from .. import gates as G
from .. import logblobs as LB
from ..gates.reviewed_paths import REVIEWED_PATHS_FIELD
from ..gates.stale_head import tested_head
from ._changed import changed_paths
from .rules_notes import refine_stale_notes

#: How a combined diff names the file a merge commit itself changed.
_CC = "diff --cc "


def is_review(evidence: object) -> bool:
    """Does this gate record carry a round's `reviewed_paths` (judged by content of the
    item's files, not by the commit it ran at)?"""
    return isinstance(LB.full(evidence or {}).get(REVIEWED_PATHS_FIELD), dict)


def _round_head(evidence: object) -> str:
    ev = LB.full(evidence or {})
    for key in ("reviewed_head", "reviewed_sha"):
        if isinstance(ev.get(key), str) and ev[key]:
            return ev[key]
    return tested_head(evidence)


def _synced_shared(repo: Path, cfg: Config, evidence: object, head: str, base: str) -> list[str]:
    """The reviewed `[lease].shared_globs` files none of the item's own commits touched since
    the round, as literal globs; [] when git cannot tell. The item's own commits are the
    non-merge ones ``head`` reaches and neither the round's head nor ``base`` does: a side
    branch of the item merged in counts, and so does a merge commit that wrote the file itself
    (a conflict resolution); what a clean sync brought from the base does not."""
    shared = list(cfg.lease.shared_globs)
    recorded = LB.full(evidence or {}).get(REVIEWED_PATHS_FIELD) or {}
    mine = [p for p in recorded if shared and is_shared(p, shared)]
    since = _round_head(evidence)
    if not mine or not since or not base:
        return []
    span = (head, f"^{since}", f"^{base}")
    # -z: the names as they are, never git's quoted spelling of them
    r = GIT.run(repo, "log", "--no-merges", "--name-only", "-z", "--pretty=format:", *span)
    if not r.ok:
        return []
    touched = {n.strip("\n") for n in r.out.split("\0")}
    out = []
    for path in mine:
        if path in touched:
            continue
        # a merge commit that wrote the file itself (a conflict resolution): `--cc` prints a
        # file only then, and the path is asked for, so its spelling in the output is not read
        scope = ("--full-history", *span, "--", f":(literal){path}")
        m = GIT.run(repo, "log", "--merges", "--cc", "-p", "--pretty=format:", *scope)
        if not m.ok:
            return []
        if not any(ln.startswith(_CC) for ln in m.out.splitlines()):
            out.append(_glob.escape(path))
    return out


def stale_reviews(
    repo: Path,
    cfg: Config,
    state: State,
    it: Item,
    cwd: Path,
    head: str,
    gates: list[str],
    base: str,
) -> dict[str, str]:
    """{gate: why} for each of ``gates`` whose passed review is not about ``head``."""
    wanted = [
        g
        for g in gates
        if (r := it.gates.get(g)) and r.outcome == "passed" and is_review(r.evidence)
    ]
    if not wanted:
        return {}
    own = changed_paths(repo, it)
    notes = G.stale_evidence_detail(state, cfg, it.id, cwd, landed=head, own=own)
    out: dict[str, str] = {}
    for gate in wanted:
        docs = [
            *cfg.review.doc_globs,
            *_synced_shared(cwd, cfg, it.gates[gate].evidence, head, base),
        ]
        refined = refine_stale_notes(
            [n for n in notes if n.gate == gate],
            it,
            cwd,
            head,
            own,
            cfg.review.triage_ignore_globs,
            docs,
            cfg.locks.review_reuse,
        )
        for note in refined:
            if note.gate == gate and not note.unverified and not note.reused:
                out[gate] = note.why
    return out
