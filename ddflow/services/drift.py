"""ONE drift calculation (D-drift-measure, D-item-base-branch).

drift(item) = the commits reachable from the item's recorded base and not from the
item's branch point (`HEAD..base`), optionally narrowed to the item's globs, plus the
decisions added or superseded that govern those globs. Every consumer -- the commit
gate (`enforce.check_drift`), `ddflow sync`, the drift notice, freshness and staleness
checks -- asks THIS module, so "behind" means one thing. Pure over git calls; nothing
here writes the event log. "Could not tell" is `behind=None`, never 0.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from ..config import Config
from ..core.globs import inside
from ..core.model import fold
from ..infra import worktree as W
from ..infra.fsio import replace_text
from ..infra.log import EventLog
from . import changes as CH

git = W.git


class Commit(NamedTuple):
    sha: str
    subject: str
    paths: tuple[str, ...]


@dataclass(frozen=True)
class DriftReport:
    """What a tree has not taken from its base. ``behind`` is None = could not tell."""

    base: str
    behind: int | None
    ahead: int = 0
    commits: tuple[Commit, ...] = ()
    #: commits touching the globs / pin files / diff paths the caller named.
    relevant: tuple[Commit, ...] = ()
    #: rulebooks changed on the base since the fork AND still different here.
    rules: tuple[str, ...] = ()
    detail: str = ""
    #: of the ``behind`` commits, those touching a path outside `[worktree].behind_ignore_globs`
    #: (the event log by default): behind in CODE. None = could not tell, like ``behind``.
    code_behind: int | None = None

    @property
    def unrelated(self) -> tuple[Commit, ...]:
        keep = {c.sha for c in self.relevant}
        return tuple(c for c in self.commits if c.sha not in keep)


@dataclass(frozen=True)
class Change:
    id: str
    how: str  # "added" | "superseded"


def _tree_item(repo: Path, here: Path, cfg: Config | None = None):
    """The live item whose worktree IS ``here``, or None.

    Found by where the item's worktree resolves; a live item wins over a finished one
    whose tree still sits at the path. An unreadable log is None: the caller then measures
    against the default branch, which is still a check, not a pass.
    """
    try:
        cfg = cfg or Config.load(repo)
        state = fold(EventLog(repo, cfg.agent.id or "", log_cfg=cfg.log).read_all(), strict=False)
    except Exception:
        return None
    here = here.resolve()
    found = [
        it
        for it in state.items.values()
        if it.worktree and it.base and not it.removed
        if W.load_path(repo, it.worktree).resolve() == here
    ]
    found.sort(key=lambda it: it.terminal)
    return found[0] if found else None


def item_globs(repo: Path, here: Path, cfg: Config | None = None) -> list[str]:
    """The globs of the item whose worktree IS ``here`` (what its commits are measured against
    for relevance), or []: a bare branch or the primary checkout owns no files."""
    it = _tree_item(repo, here, cfg)
    return [str(g) for g in it.globs] if it is not None else []


def item_base(repo: Path, here: Path, cfg: Config | None = None) -> str:
    """The recorded `Item.base` of the item whose worktree IS ``here``, or "".

    Found by where the item's worktree resolves; a live item wins over a finished one
    whose tree still sits at the path. An unreadable log is "": the caller then measures
    against the default branch, which is still a check, not a pass.
    """
    it = _tree_item(repo, here, cfg)
    return it.base if it is not None and it.base else ""


def item_id(repo: Path, here: Path, cfg: Config | None = None) -> str:
    """The id of the item whose worktree IS ``here``, or "" (a bare branch, or no item).

    The commit gate's stale-rules remedy names it: `ddflow sync <id> --keep-local` works
    from anywhere, while the bare `ddflow sync --keep-local` has to resolve the item from
    the tree the caller stands in -- which a CLI caller whose identity does not match the
    tree's derived one cannot (B-sync-remedy-not-an-item-worktree).
    """
    it = _tree_item(repo, here, cfg)
    return it.id if it is not None else ""


def item_reclaimed(repo: Path, here: Path, cfg: Config | None = None) -> bool:
    """Whether ``here`` is an item's worktree whose lease was taken over from a PRIOR
    holder -- a re-claim of a crashed agent's (or an earlier claim's) tree, the recovery
    resume/salvage case -- told apart from a FRESH claim by the lease's ``prior_holder``
    being set.

    ``stale_rules`` blocks a commit on a branch whose base moved its rules, because a
    session loads rules once and the holder would be following the old ones. A re-claim
    is not that: it preserves work the prior holder already wrote, so the salvage commit
    must be allowed to land without first forcing a full base merge (B972b7282ce). Read
    only in the drift gate's rare refused path, off ``_tree_item``'s existing fold."""
    it = _tree_item(repo, here, cfg)
    return bool(it is not None and it.lease is not None and it.lease.prior_holder)


def base_of(repo: Path, tree: Path, cfg: Config | None = None) -> str:
    """The branch ``tree``'s work merges into: its item's recorded base, else the default
    branch. Not literal `main`: a stacked or gitflow task forks from its dependency's
    branch or a release line. A recorded base that no longer resolves (a stacked
    dependency deleted after it landed) falls back to the default branch."""
    base = item_base(repo, tree, cfg)
    if base and git(tree, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}").ok:
        return base
    return W.default_branch(repo)


def _negative_refs(rng: tuple[str, ...]) -> tuple[str, ...]:
    """The excluded base/tree refs from a git revision range (e.g. ``HEAD`` in ``HEAD..main``)."""
    refs: list[str] = []
    for arg in rng:
        ref = ""
        if arg.startswith("^"):
            ref = arg[1:]
        elif ".." in arg and "..." not in arg:
            ref = arg.split("..", 1)[0] or "HEAD"
        if ref and ref not in refs:
            refs.append(ref)
    return tuple(refs)


def _merge_base(tree: Path, a: str, b: str) -> str | None:
    mb = git(tree, "merge-base", a, b)
    if mb.ok:
        return mb.out.strip()
    return "" if mb.code == 1 else None


def _diff_names(tree: Path, a: str, b: str) -> set[str] | None:
    d = git(tree, "-c", "core.quotepath=off", "diff", "--no-renames", "--name-only", a, b)
    return set(d.out.splitlines()) if d.ok else None


def _filter_by_parents(
    tree: Path,
    sha: str,
    p1: str,
    parents_rest: tuple[str, ...],
    neg: str,
    keep: set[str],
    neg_diff: set[str] | None = None,
) -> set[str] | None:
    out = set(keep)
    for p2 in parents_rest:
        base_sha = _merge_base(tree, neg, p2)
        if base_sha is None:
            return None
        if not base_sha or base_sha == p1:
            continue
        changed = _diff_names(tree, base_sha, sha)
        if changed is None:
            return None
        if neg_diff is not None and base_sha == p2:
            # Both p1 and p2 are already in neg: only keep paths that actually differ from neg.
            changed &= neg_diff
        out &= changed
        if not out:
            return set()
    return out


def _merge_paths(
    tree: Path,
    sha: str,
    parents: tuple[str, ...],
    paths: tuple[str, ...],
    neg_refs: tuple[str, ...],
) -> tuple[str, ...] | None:
    """Filter out paths on a merge commit that only echo changes already reachable from
    ``neg_refs`` (e.g. a side-branch sync merge importing base commits already in HEAD), while
    preserving genuinely new base changes and merge conflict-resolution edits."""
    p1 = parents[0]
    keep = set(paths)
    for neg in neg_refs:
        anc = git(tree, "merge-base", "--is-ancestor", p1, neg)
        if not anc.ok and anc.code != 1:
            return None
        neg_diff: set[str] | None = None
        if anc.ok:
            neg_diff = _diff_names(tree, neg, sha)
            if neg_diff is None:
                return None
        base_keep = _filter_by_parents(tree, sha, p1, parents[1:], neg, keep, neg_diff)
        if base_keep is None:
            return None
        if anc.ok:
            assert neg_diff is not None
            competing: set[str] = set()
            for p2 in parents[1:]:
                mb_12 = _merge_base(tree, p1, p2)
                if mb_12 is None:
                    return None
                if mb_12:
                    p1_changed = _diff_names(tree, mb_12, p1)
                    if p1_changed is None:
                        return None
                    competing |= p1_changed & neg_diff
            keep &= base_keep | competing
        else:
            keep = base_keep
        if not keep:
            return ()
    return tuple(p for p in paths if p in keep)


def _commits(tree: Path, *rng: str) -> tuple[Commit, ...] | None:
    # A merge lists the paths it brought (against its first parent), not nothing,
    # excluding echoes of changes already reachable from the range's negative refs.
    r = git(tree, "-c", "core.quotepath=off", "log", "--diff-merges=first-parent", "--no-renames", "--name-only",
            "--format=%x01%H%x1f%P%x1f%s", *rng)  # fmt: skip
    if not r.ok:
        return None
    seen: dict[str, tuple[str, list[str]]] = {}
    parents_of: dict[str, tuple[str, ...]] = {}
    for chunk in r.out.split("\x01"):
        if not chunk.strip():
            continue
        head, _, rest = chunk.partition("\n")
        sha, _, tail = head.partition("\x1f")
        parents_raw, _, subject = tail.partition("\x1f")
        parents_of.setdefault(sha, tuple(parents_raw.split()))
        paths = seen.setdefault(sha, (subject, []))[1]
        paths.extend(p for p in rest.splitlines() if p and p not in paths)
    neg_refs = _negative_refs(rng)
    out: list[Commit] = []
    for sha, (subj, ps) in seen.items():
        paths = tuple(ps)
        parents = parents_of[sha]
        if len(parents) > 1 and neg_refs and paths:
            filtered = _merge_paths(tree, sha, parents, paths, neg_refs)
            if filtered is None:
                return None
            paths = filtered
        out.append(Commit(sha, subj, paths))
    return tuple(out)


def commits_touching(
    tree: Path, since_sha: str, base: str, globs: Iterable[str]
) -> tuple[tuple[Commit, ...], tuple[Commit, ...]] | None:
    """``(commits the base gained after ``since_sha``, those of them touching ``globs``)``, or None
    when git could not say. The window is ``since_sha..base``, whatever the tree has taken."""
    if not since_sha:  # `..base` would mean HEAD..base: an empty stamp is unknown, not "from HEAD"
        return None
    got = _commits(tree, f"{since_sha}..{base}")
    if got is None:
        return None
    return got, tuple(c for c in got if _touches(c, globs))


def sha_time(tree: Path, sha: str) -> str:
    """The committer time of ``sha`` as an ISO string, or "" (does not resolve): when a `fresh:<sha>`
    stamp was taken, for the decisions and finished items that came after it."""
    r = git(tree, "show", "-s", "--format=%cI", f"{sha}^{{commit}}")
    return r.out.strip() if r.ok else ""


def sha_before(tree: Path, base: str, ts: str) -> str:
    """The newest commit of ``base`` made at or before the ISO time ``ts``, or "" (none, or git
    could not say): where the base stood when a task was filed or last reviewed."""
    r = git(tree, "rev-list", "-1", f"--until={ts}", base)
    return r.out.strip() if r.ok else ""


def _touches_code(c: Commit, ignore: Iterable[str]) -> bool:
    """Does the commit change any path the ignore list does not cover?"""
    gl = tuple(ignore)
    if not gl:
        return True  # nothing is ignored: every commit counts, an empty one too
    return any(not any(inside(p, g) for g in gl) for p in c.paths)


def _code_behind(
    tree: Path, base: str, ignore: tuple[str, ...], listed: tuple[Commit, ...] | None, ranged: bool
) -> int | None:
    """How many commits of HEAD..base touch code. ``listed`` is that range's commit list when
    the caller already holds it whole (``ranged``); else it is read here."""
    commits = listed if ranged else _commits(tree, f"HEAD..{base}")
    if commits is None:
        return None
    return sum(1 for c in commits if _touches_code(c, ignore))


def _touches(c: Commit, globs: Iterable[str]) -> bool:
    gl = tuple(globs)
    return any(inside(p, g) for p in c.paths for g in gl)


def _rules(tree: Path, base: str, rulebooks: tuple[str, ...]) -> tuple[str, ...] | None:
    # Three dots: what changed on `base` since the merge base, not this branch's edits.
    changed = CH.changed_paths(
        tree, "HEAD", tip=base, include=("committed",), renames=True, pathspec=rulebooks
    )
    if changed is None:
        return None
    if changed:
        # ...AND still different here: a rulebook already taken by cherry-pick is no drift.
        differ = CH.changed_paths(
            tree, "HEAD", tip=base, include=("committed",), fork=False, renames=True,
            pathspec=changed, literal=True,
        )  # fmt: skip
        if differ is None:
            return None
        changed = [p for p in changed if p in set(differ)]
    return tuple(changed)


def measure(
    repo: Path,
    tree: Path,
    base: str = "",
    *,
    since: str | None = None,
    cfg: Config | None = None,
    rulebooks: tuple[str, ...] = (),
    globs: Iterable[str] = (),
    pin_files: Iterable[str] = (),
    diff_paths: Iterable[str] = (),
) -> DriftReport:
    """How far ``tree`` is behind ``base`` (default `base_of`). With ``since`` (a sha)
    the commits are those the base gained after it, so a notice fires once per change."""
    base = base or base_of(repo, tree, cfg)
    ignore = _ignore_globs(repo, cfg)
    n = git(tree, "rev-list", "--count", f"HEAD..{base}")
    if not n.ok or not n.out.isdigit():
        return DriftReport(base, None, detail=n.err or n.out or "git rev-list failed")
    behind = int(n.out)
    a = git(tree, "rev-list", "--count", f"{base}..HEAD")
    ahead = int(a.out) if a.ok and a.out.isdigit() else 0
    if behind == 0:
        return DriftReport(base, 0, ahead, code_behind=0)
    # Never more than HEAD..base: what the tree already carries is not drift.
    rng = [base, f"^{since}", "^HEAD"] if since else [f"HEAD..{base}"]
    commits = _commits(tree, *rng)
    if commits is None:
        return DriftReport(base, None, ahead, detail=f"git could not list the commits of {base}")
    rules = ()
    if rulebooks:
        got = _rules(tree, base, rulebooks)
        if got is None:
            return DriftReport(base, None, ahead, detail=f"git could not diff HEAD...{base}")
        rules = got
    spec = (*globs, *pin_files, *diff_paths)
    relevant = tuple(c for c in commits if spec and _touches(c, spec))
    code = _code_behind(tree, base, ignore, commits, ranged=since is None)
    return DriftReport(base, behind, ahead, commits, relevant, rules, code_behind=code)


def _ignore_globs(repo: Path, cfg: Config | None) -> tuple[str, ...]:
    """`[worktree].behind_ignore_globs`: the paths whose commits do not make a tree behind.

    A config that cannot be read or parsed ignores nothing: every commit counts, as before
    the knob existed, rather than the drift check failing on a damaged file."""
    try:
        return tuple((cfg or Config.load(repo)).worktree.behind_ignore_globs)
    except (OSError, ValueError):
        return ()


def moved_or_gone(
    tree: Path, paths: Iterable[str], since_sha: str, tip: str = "HEAD"
) -> dict[str, str | None] | None:
    """Which of ``paths`` were renamed (-> new path) or deleted (-> None) between
    ``since_sha`` and ``tip``. A path not in the result is where it was; None = git could
    not say, which is NOT "nothing moved"."""
    want = set(paths)
    r = git(tree, "-c", "core.quotepath=off", "diff", "--name-status", "-M", since_sha, tip)
    if not r.ok:
        return None
    out: dict[str, str | None] = {}
    for line in r.out.splitlines():
        kind, *names = line.split("\t")
        if kind.startswith("R") and names[0] in want:
            out[names[0]] = names[-1]
        elif kind == "D" and names[0] in want:
            out[names[0]] = None
    return out


def decisions_changed(state, globs: Iterable[str], since_at: str) -> list[Change]:
    """Decisions governing ``globs`` that were recorded, or superseded, after the ISO
    timestamp ``since_at``. A decision with no globs governs nothing here."""
    gl = tuple(globs)
    out: list[Change] = []
    for d in state.decisions.values():
        if not any(inside(g, dg) or inside(dg, g) for g in gl for dg in d.globs):
            continue
        if d.at and d.at > since_at:
            out.append(Change(d.id, "added"))
        by = state.decisions.get(d.superseded_by) if d.superseded_by else None
        # Superseded after since_at whatever d.at is: the superseder is newer than the event.
        if by is not None and by.at and by.at > since_at and not (d.at > since_at):
            out.append(Change(d.id, "superseded"))
    return sorted(out, key=lambda c: (c.id, c.how))


def stamp(tree: Path, base: str) -> str:
    """The sha of ``base`` now, for a created_at_sha field; "" when it does not resolve."""
    r = git(tree, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    return r.out if r.ok else ""


def uncovered(tree: Path, merged_shas: Iterable[str], tested_sha: str) -> list[str]:
    """The merged shas that are NOT ancestors of the tested sha."""
    return [
        s for s in merged_shas if not git(tree, "merge-base", "--is-ancestor", s, tested_sha).ok
    ]


def is_covered(tree: Path, merged_shas: Iterable[str], tested_sha: str) -> bool:
    return not uncovered(tree, merged_shas, tested_sha)


def _seen_path(repo: Path) -> Path:
    return repo / ".ddflow" / "local" / "last-seen"


def last_seen(repo: Path, tree: Path) -> str:
    """The base sha last reported for ``tree`` ("" = never). Machine-local, git-ignored."""
    try:
        return json.loads(_seen_path(repo).read_text()).get(str(tree.resolve()), "")
    except (OSError, ValueError, AttributeError):
        return ""


def set_last_seen(repo: Path, tree: Path, sha: str) -> None:
    p = _seen_path(repo)
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data[str(tree.resolve())] = sha
    p.parent.mkdir(parents=True, exist_ok=True)
    replace_text(p, json.dumps(data, sort_keys=True))


@dataclass(frozen=True)
class Move:
    """One path that moved: an old path to its new path, and how (MV-path-moves)."""

    old: str
    new: str
    how: str  # "rename" | "split"


def _split_target(old: str) -> str:
    """The ``module/__init__.py`` path a deleted python module ``old`` split into, or "".
    A package split only splits a python module into its OWN package directory, so a
    deleted non-module never fakes a split (MV-path-moves)."""
    if not old.endswith(".py") or not old[:-3]:
        return ""
    return f"{old[:-3]}/__init__.py"


def moves_between(tree: Path, before: str, after: str) -> list[Move] | None:
    """Every rename, move and package split in what ``after`` did since ``before``, or None
    when git could not say (never "nothing moved"). A rename is git's own ``-M`` content
    detection, so it is one edge each of a plain move, a move plus edit, and a many-into-one
    file merge. A package split is ``X`` deleted while ``X/__init__.py`` is added: git keeps
    the module body's rename into ``__init__.py`` only when enough content survives, so the
    shape is detected in parallel and recorded as its own ``split`` record (RF-* and the
    split-* tasks). A many-into-one file merge is git's own ``-M`` rename links (each old
    path into the new file), not ``-C`` copy detection: a copy is not a move."""
    r = git(
        tree,
        "-c",
        "core.quotepath=off",
        "-c",
        "diff.renames=true",
        "diff",
        "--name-status",
        "-M",
        "-z",
        before,
        after,
    )
    if not r.ok or ("rename" in (r.err or "") and "skipp" in (r.err or "")):
        return None
    added: set[str] = set()
    deleted: set[str] = set()
    out: list[Move] = []
    # A `-z --name-status` stream is ``R100`` NUL old NUL new, or ``A``/``D``/``M`` NUL path;
    # `-c diff.renames=true` excludes copies, so only a rename carries two path fields.
    tokens = [p for p in r.out.split("\0") if p]
    i = 0
    while i < len(tokens):
        kind = tokens[i]
        n = 2 if kind.startswith("R") else 1
        names = tokens[i + 1 : i + 1 + n]
        if kind.startswith("R") and len(names) == n:
            out.append(Move(names[0], names[-1], "rename"))
        elif kind == "A" and names:
            added.add(names[0])
        elif kind == "D" and names:
            deleted.add(names[0])
        i += 1 + n
    for old in sorted(deleted):
        target = _split_target(old)
        if target in added:
            out.append(Move(old, target, "split"))
    return out
