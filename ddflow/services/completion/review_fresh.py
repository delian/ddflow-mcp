"""Which differences make a passed review stale, for every reader (Bbf899e9183).

`ddflow merge`, `gate status`, `sync`, `complete` and the report all ask here: the note printed
as "passed on a different tree" (`stale_evidence_detail` narrowed by `refine_stale_notes`: the
files the round reviewed or the item changes differ, wording and tests answering a finding
aside, a review kept under `[locks].review_reuse` aside). Not counted either (`exempt_globs`):
a pin file, which no review reads, whether the item changed it before the round or only after it
(B-late-pin-makes-reviews-stale: pins are re-recorded last), and a file under `[lease].shared_globs` that no commit of the
item's own touched since the round (B4b94cc1dc6: main's change arriving by a sync)."""

from __future__ import annotations

import glob as _glob
from dataclasses import replace
from pathlib import Path

from ...adapters import git as GIT
from ...config import Config
from ...core.admission import is_shared
from ...core.model import Item, State
from ...infra import worktree as W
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
    the round; [] when git cannot tell. The item's own commits are the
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
            out.append(path)
    return out


def _unread(tree: Path, cfg: Config, *, kept: bool = False) -> list[str]:
    """A file `ddflow review` leaves out of the diff (a pin file of the item's own ``tree``,
    regenerated and never read) cannot make a review stale (B005413b47c): a literal glob per file, a directory as `dir/**`.
    ``kept``: only what is there still."""
    if not cfg.review.exclude_pin_files:
        return []
    files = [f for f in pins.pin_files(tree, cfg) if not kept or (tree / f).exists()]
    return [_glob.escape(f) + ("**" if f.endswith("/") else "") for f in files]


def exempt_globs(
    cwd: Path, cfg: Config, evidence: object, head: str, base: str, landing: str = ""
) -> list[str]:
    """THE rule of which moved files do not count against the review ``evidence`` records:
    `[review].doc_globs`, the pin files and what only a sync brought to a shared file, as the
    ``docs`` of `refine_stale_notes`. ``head`` is what is compared ("" = the working tree,
    where a shared file edited and not committed is nobody's sync); ``base`` is what the item's
    own commits are told apart from ("" = unknown, so no shared file is exempt). ``landing`` is
    the commit compared when it is not ``head``: a shared file it wrote itself is no sync."""
    synced = _synced_shared(cwd, cfg, evidence, head or "HEAD", base)
    if not head:
        synced = [p for p in synced if _clean(cwd, p)]
    if landing:
        synced = [p for p in synced if _as_merged(cwd, base, head, landing, p)]
    return [*cfg.review.doc_globs, *_unread(cwd, cfg), *map(_glob.escape, synced)]


def _clean(cwd: Path, path: str) -> bool:
    """Is ``path`` as committed in ``cwd``? False when git cannot tell."""
    seen = GIT.run(cwd, "status", "--porcelain", "--", f":(literal){path}")
    return seen.ok and not seen.out.strip()


def _as_merged(cwd: Path, base: str, head: str, landing: str, path: str) -> bool:
    """Does ``landing`` hold ``path`` as a clean merge of ``head`` into ``base`` does (a merge
    commit or a squash)? False on a conflict anywhere and when git cannot tell."""
    tree = GIT.run(cwd, "merge-tree", "--write-tree", "--no-messages", base, head)
    if not tree.ok:
        return False
    merged = tree.out.split()[0]
    return GIT.run(cwd, "diff", "--quiet", merged, landing, "--", f":(literal){path}").ok


def refine_review_notes(
    notes: list,
    it: Item,
    cfg: Config,
    cwd: Path,
    landed: str,
    own: list[str] | None,
    *,
    head: str,
    base: str,
    landing: str = "",
) -> list:
    """`refine_stale_notes` under `exempt_globs`, gate by gate: what a sync brought depends on
    the head each round saw. ``head`` and ``base`` as in `exempt_globs`."""
    passed = (g for g, r in it.gates.items() if r.outcome == "passed" and is_review(r.evidence))
    # A pin file the round has no record of, as `exempt_globs` speaks of recorded files only. One
    # that is gone still counts, as a recorded one does.
    late = _unread(cwd, cfg, kept=True)
    out = []
    for gate in dict.fromkeys([*(n.gate for n in notes), *passed]):
        rec = it.gates.get(gate)
        refined = refine_stale_notes(
            [n for n in notes if n.gate == gate],
            it,
            cwd,
            landed,
            own,
            [*cfg.review.triage_ignore_globs, *late],
            exempt_globs(cwd, cfg, rec.evidence if rec else None, head, base, landing),
            cfg.locks.review_reuse,
        )
        out += [n for n in refined if n.gate == gate]
    return sorted(out)


def refine_item_notes(
    repo: Path, cfg: Config, it: Item, cwd: Path, landed: str, own: list[str] | None, notes: list
) -> list:
    """`refine_review_notes` for a reader that is not the merge: the head and base merge would
    have judged by. Once the item landed the base branch holds its commits, so they are told
    apart from the base as it was before the landing; no record of that, no shared exemption.
    ``HEAD`` stays the head when it is what is compared (a kept worktree): a commit made there
    after the landing is the item's own and must still count."""
    head, landing = landed, ""
    if it.merged_sha or it.landed_after:  # landed: the base holds the item's commits now
        base = it.landed_before
        if landed not in ("", "HEAD") and it.merged_head and landed != it.merged_head:
            head, landing = it.merged_head, landed
    else:
        base = it.base or cfg.worktree.base_ref or W.default_branch(repo)
    return refine_review_notes(
        notes, it, cfg, cwd, landed, own, head=head, base=base, landing=landing
    )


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
    mine = [n for n in notes if n.gate in wanted]
    for gate in wanted:
        ev = LB.full(it.gates[gate].evidence or {})
        if not any(n.gate == gate for n in mine) and not any(ev.get(k) for k in _JUDGED_BY):
            # a legacy record with no tree and no kind was judged by nobody (B0a3ea4b1a4):
            # ask for its file list to be compared all the same
            mine.append(StaleNote(gate, ""))
    out: dict[str, str] = {}
    for note in refine_review_notes(mine, it, cfg, cwd, head, own, head=head, base=base):
        if note.gate not in wanted or note.reused:
            continue
        if note.why and not note.unverified:
            out[note.gate] = note.why
        elif note.gate not in out:
            out[note.gate] = ""  # could not be compared: not fresh, not shown stale either
    return out
