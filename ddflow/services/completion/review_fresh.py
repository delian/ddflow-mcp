"""Is a passed review still about the head `ddflow merge` is about to land (B978b46ac45)?

The answer is `complete`'s own: the note it prints as "passed on a different tree"
(`stale_evidence_detail` narrowed by `refine_stale_notes`: the files the round reviewed or the
item changes differ, wording and tests answering a finding aside, a review kept under
`[locks].review_reuse` aside). One difference, for the merge only (B4b94cc1dc6): a file under
`[lease].shared_globs` that no commit of the item's own touched since the round is main's
change arriving by a sync, not new work of the item, so it stales nothing here."""

from __future__ import annotations

import glob as _glob
from dataclasses import replace
from pathlib import Path

from ...adapters import git as GIT
from ...config import Config
from ...core.admission import is_shared
from ...core.model import Item, State
from .. import gates as G
from .. import logblobs as LB
from .. import pins
from ..gates.reviewed_paths import REVIEWED_PATHS_FIELD
from ..gates.stale_head import tested_head
from ..gates.stale_why import StaleNote
from ._changed import changed_paths
from .rules_notes import refine_stale_notes

#: How a combined diff names the file a merge commit itself changed.
_CC = "diff --cc "


#: What lets the stale-evidence rule judge a record by itself: its tree, or its review kind.
_JUDGED_BY = ("tree_sha", "source_tree", "review_kind")


def is_review(evidence: object) -> bool:
    """Does this gate record carry a round's `reviewed_paths` (judged by content of the
    item's files, not by the commit it ran at)? An empty one names nothing to judge by."""
    paths = LB.full(evidence or {}).get(REVIEWED_PATHS_FIELD)
    return isinstance(paths, dict) and bool(paths)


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
    (a conflict resolution); what a clean sync brought from the base does not. A file that is
    gone at ``head`` stays a difference whoever removed it (as for `[review].doc_globs`): the
    review is asked again rather than guessed about."""
    shared = list(cfg.lease.shared_globs)
    recorded = LB.full(evidence or {}).get(REVIEWED_PATHS_FIELD) or {}
    mine = [p for p in recorded if shared and is_shared(p, shared)]
    since = _round_head(evidence)
    if not mine or not since or not base:
        return []
    if not GIT.run(repo, "merge-base", "--is-ancestor", since, head).ok:
        return []  # the branch does not hold the round's head: nothing since it is a sync
    out = []
    for path in mine:
        # each path is asked for by name, so no name is ever read back from git's output: its
        # own commits first, then a merge commit that wrote the file itself (a conflict
        # resolution; `--cc` prints a file only then)
        scope = ("--full-history", head, f"^{since}", f"^{base}", "--", f":(literal){path}")
        own = GIT.run(repo, "log", "--no-merges", "-1", "--pretty=format:%H", *scope)
        cc = GIT.run(repo, "log", "--merges", "--cc", "-p", "--pretty=format:", *scope)
        if not own.ok or not cc.ok:
            return []
        if not own.out.strip() and not any(ln.startswith(_CC) for ln in cc.out.splitlines()):
            out.append(_glob.escape(path))
    return out


def _unread(tree: Path, cfg: Config) -> list[str]:
    """A file `ddflow review` leaves out of the diff (a pin file of the item's own ``tree``,
    regenerated and never read) cannot make a review stale (B005413b47c): a literal glob per file, a directory as `dir/**`."""
    if not cfg.review.exclude_pin_files:
        return []
    return [_glob.escape(f) + ("**" if f.endswith("/") else "") for f in pins.pin_files(tree, cfg)]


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
    """{gate: why} for each of ``gates`` whose passed review is not about ``head``; an empty
    why is a review that could not be compared at all (legacy evidence, an unreadable tree):
    the caller judges that one by its commit, never as fresh."""
    wanted = [
        g
        for g in gates
        if (r := it.gates.get(g)) and r.outcome == "passed" and is_review(r.evidence)
    ]
    if not wanted:
        return {}
    own = changed_paths(repo, it)
    # a gate asked for here is weighed although `[gates].evidence_required` leaves it out (a
    # project's own reviewer gate, B46c07428d2): this check is about the gates it was given
    asked = dict.fromkeys([*cfg.gates.evidence_required, *wanted])
    weigh = replace(cfg, gates=replace(cfg.gates, evidence_required=list(asked)))
    notes = G.stale_evidence_detail(state, weigh, it.id, cwd, landed=head, own=own)
    out: dict[str, str] = {}
    unread = _unread(cwd, cfg)
    for gate in wanted:
        docs = [
            *cfg.review.doc_globs,
            *unread,
            *_synced_shared(cwd, cfg, it.gates[gate].evidence, head, base),
        ]
        mine = [n for n in notes if n.gate == gate]
        ev = LB.full(it.gates[gate].evidence or {})
        if not mine and not any(ev.get(k) for k in _JUDGED_BY):
            # a legacy record with no tree and no kind was judged by nobody (B0a3ea4b1a4):
            # ask for its file list to be compared all the same
            mine = [StaleNote(gate, "")]
        refined = refine_stale_notes(
            mine,
            it,
            cwd,
            head,
            own,
            cfg.review.triage_ignore_globs,
            docs,
            cfg.locks.review_reuse,
        )
        for note in refined:
            if note.gate != gate or note.reused:
                continue
            if note.why and not note.unverified:
                out[gate] = note.why
            elif gate not in out:
                out[gate] = ""  # could not be compared: not fresh, not shown stale either
    return out
