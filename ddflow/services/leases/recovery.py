"""Crash recovery: scan and sweep a repo for work a crash could have left behind.

``scan`` reports expired leases, orphaned worktrees and stale-running items; ``sweep``
records expiry for the un-salvageable ones only.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from ...adapters import git as G
from ...adapters.clock import DEFAULT as CLOCK
from ...config import Config
from ...config_sections._layers import read_toml
from ...core import schedule
from ...core.model import DONE, REVIEW, Item, Lease, State
from ...infra import worktree as W
from ...infra.gitbatch import RepoFacts
from ...infra.log import EventLog
from .. import branchsync as BS
from .. import drift as DRIFT
from .. import leases as _leases
from .. import treefence as TF
from ..leaseclock import foreign
from .common import _fold, record_expiry_attempt
from .lifecycle import expire
from .model import Recovery
from .recovery_notes import _no_git_entry, _note_no_git, _note_stale_base_ref


def _expired_lease(it: Item, lease: Lease | None, now: float, grace_s: int) -> bool:
    """Is ``it`` owed an ``expired_lease`` finding for a lease that is no longer live?

    A DONE item whose lease lapsed but was never cleared is owed nothing: ``complete``
    keeps the expired lease record (nothing clears it) and `release --note salvaged` on
    it is a no-op ('no lease'), so an expired-lease finding would read stale relative to
    the item's actual state and overstate crash-orphans (Ba73b94a6ad). An ABANDONED item
    is not "done": its branch may still hold work worth salvaging, so it stays reportable.
    """
    return bool(lease) and not lease.live(now, grace_s) and it.state != DONE


def scan(
    log: EventLog,
    cfg: Config,
    repo: Path,
    *,
    now: float | None = None,
    state: State | None = None,
    view: bool = False,
    capture_fence: bool | None = None,
) -> list[Recovery]:
    """Find everything a crash could have left behind, and say what to do with each.

    Three distinct situations, deliberately not merged:

    * **expired_lease** — the holder stopped renewing. Its worktree may hold work.
    * **orphan_worktree** — a worktree exists for an item with no live lease.
    * **stale_running** — the item is RUNNING with no lease at all: the agent died
      between starting and claiming, or someone released without finishing.

    Each carries the measured state of the tree (dirty files, unmerged commits), because
    "is there work in here?" is the only question that decides the remedy, and guessing
    it from the item's status is exactly how real work gets deleted.

    The repository-wide git answers (base branch, commits ahead, which merged commits the
    base holds) are asked once per scan (`RepoFacts`), not once per tree. ``view`` is a
    read-only report (`status`, `brief`): it measures at most ``lease.scan_view_trees_max``
    trees and weighs at most ``lease.scan_view_verdicts_max`` completions, because each is
    a process (or dozens) per tree; the trees are ranked by their unmerged-commit signal
    first, and a tree left unmeasured past the cap is ``salvageable = None`` with
    ``budget_capped = True`` -- unknown, never clean, but counted quietly by the brief.
    ``recover`` and ``sweep`` are never capped.
    """
    now = CLOCK.wall() if now is None else now
    if (
        state is None
    ):  # a caller that already folded this log passes its State (one fold per command)
        state = _fold(log)
    # The same live-lease view the scheduler computes, so `schedule.interrupted` is
    # answering about the same moment `next` would.
    live = state.active_leases(now, cfg.lease.grace_s)
    out: list[Recovery] = []
    facts = RepoFacts(repo)
    cache: dict = {}
    budget = _Budget(
        cfg.lease.scan_view_trees_max if view else None,
        cfg.lease.scan_view_verdicts_max if view else None,
    )
    _prefetch_landed(state, cfg, facts)

    pending: list[tuple[Recovery, object]] = []  # items whose trees still need measuring
    for it in state.items.values():
        if it.removed:
            continue
        lease = it.lease
        if _expired_lease(it, lease, now, cfg.lease.grace_s):
            # Prefer whichever source actually names a tree. These should agree, and
            # after the renew fix they do -- but if they ever diverge, trusting the
            # empty one produces "nothing to salvage" over real work, which is the one
            # error this function must never make.
            rec = Recovery(
                item=it.id,
                holder=lease.holder,
                kind="expired_lease",
                adopted=it.adopted,
                worktree=lease.worktree or it.worktree,
                branch=lease.branch or it.branch,
                age_s=now - lease.renewed_at,
            )
            if foreign(lease, log.clone_id(create=False)):
                # Its tree lives in the OTHER clone, so "gone" here proves nothing, and
                # `release` would take a live claim from its owner (B5a6651cd8e).
                rec.salvageable = None  # not measurable from here: never swept
                rec.advice = (
                    f"worktree is in another clone (held by {lease.holder}, clone "
                    f"{lease.clone}); ask its owner"
                )
                out.append(rec)
            else:
                pending.append((rec, it))
        elif not lease and it.worktree and it.state != REVIEW:
            # REVIEW is excluded: its tree is held open ON PURPOSE, for the round of
            # changes a reviewer may request, and the request is its custodian. Reported
            # as an orphan it led every brief as "salvage this" (RESEARCH R16).
            if it.terminal and _tree_is_gone(repo, it.worktree):
                # Finishing an item never clears its recorded worktree, so a finished item
                # whose tree was removed would be re-reported on every run with nothing to
                # do (B999669a8df). An UNFINISHED item that lost its tree still is reported:
                # it may have lost work.
                continue
            rec = Recovery(
                item=it.id,
                holder="(none)",
                kind="orphan_worktree",
                adopted=it.adopted,
                worktree=it.worktree,
                branch=it.branch,
            )
            pending.append((rec, it))
        elif schedule.interrupted(state, it, live):
            # Same predicate the scheduler uses, so `recover` and `next` cannot
            # disagree about which items are mid-flight with nobody on them.
            rec = Recovery(
                item=it.id,
                holder="(none)",
                kind="stale_running",
                advice=f"`ddflow claim {it.id}` to resume, or `ddflow block {it.id} --reason ...`",
            )
            out.append(rec)

    # Spend the tree-measurement budget where real work most likely is: a read-only view
    # caps `git status` calls (``lease.scan_view_trees_max``), and measuring in state order
    # let a run of clean merged leftovers eat the budget before the one tree holding an
    # unmerged commit was looked at, which reported it "NOT MEASURED" (Bfb4b6306d1). The
    # unmerged-commit count is already a batched, repository-wide answer, so it ranks the
    # candidates for free where per-tree status would still be the capped process.
    base = facts.base(cfg.worktree.base_ref)
    rank_keyed = [
        (_measure_signal(rec, repo, base, facts), idx, rec, it)
        for idx, (rec, it) in enumerate(pending)
    ]
    rank_keyed.sort(key=lambda x: (x[0], x[1]))
    for _sig, _idx, rec, it in rank_keyed:
        # Reporting-only view scans never hash working content; plan/apply scans do the
        # optional exact-content measurement only when a fenced decision actually needs it.
        _measure(
            rec, repo, cfg, facts, budget, not view if capture_fence is None else capture_fence
        )
        _note_landed(rec, it, state, cfg, repo, facts, budget, cache=cache)
        out.append(rec)
    return sorted(out, key=lambda r: (r.kind, r.item))


def _measure_signal(
    rec: Recovery,
    repo: Path,
    base: str,
    facts: RepoFacts,
) -> tuple:
    """Rank a tree-carrying recovery candidate before the view's measurement budget is
    spent: unmerged commits first (most likely to hold work), a HEAD git could not resolve
    next (possibly unreadable), a base-equal HEAD last (only status could still find
    uncommitted files, which stays bounded by the cap), and a gone tree last of all (it is
    measured by a cheap branch probe, not a ``git status``, so it never spends the budget).

    The ahead count comes from ``RepoFacts``, asked once per scan across every worktree, so
    this rank costs nothing the scan was not already paying. Unknown ranks below unmerged but
    above resolved-clean: ranking an unknown LAST would push a possibly-unreadable tree past
    the cap, and ranking it FIRST would let every queryable tree hide a genuinely unmerged
    one."""
    wt = W.load_path(repo, rec.worktree) if rec.worktree else None
    if not wt or not wt.exists() or _no_git_entry(wt):
        return (3, 0)  # gone, or no .git to measure: the cheap path, in any order
    ahead = facts.ahead(wt, base)
    if ahead > 0:
        return (0, -ahead)  # most unmerged first
    if ahead == -1:
        return (1, 0)  # HEAD unknown: possibly unreadable, measure before the clean
    return (2, 0)  # equal to base: measure clean last, so it does not starve real work


class _Budget:
    """What a read-only view may spend: trees measured, completions weighed (None: no cap)."""

    def __init__(self, trees: int | None, verdicts: int | None):
        self.trees = trees
        self.verdicts = verdicts

    def take_tree(self) -> bool:
        return self._take("trees")

    def take_verdict(self) -> bool:
        return self._take("verdicts")

    def _take(self, name: str) -> bool:
        left = getattr(self, name)
        if left is None:
            return True
        if left <= 0:
            return False
        setattr(self, name, left - 1)
        return True


def _prefetch_landed(state: State, cfg: Config, facts: RepoFacts) -> None:
    """One query for which merged commits the base holds, before the per-item checks: asked
    only about the items a recovery can be reported for (an unfinished item with a lapsed
    lease or a leftover tree), so a state with none needs no git answer at all."""
    shas = [
        it.merged_sha
        for it in state.items.values()
        if not it.removed
        and not it.terminal
        and it.merged_sha
        and (it.lease is not None or it.worktree)
        and it.gate_outcome("merge") == "passed"
    ]
    if shas:
        facts.prefetch_on_base(shas, facts.base(cfg.worktree.base_ref))


def _tree_is_gone(repo: Path, recorded: str) -> bool:
    """Does the recorded worktree path no longer exist?"""
    wt = W.load_path(repo, recorded) if recorded else None
    return not wt or not wt.exists()


def open_session_model(st: State, agent: str) -> str:
    """The model ``agent`` declared on its most recent session, OPEN or ENDED, or "".

    Only this agent's: another agent's session names another author, and borrowing its
    model would judge reviewer independence against the wrong family. A session names an
    agent, not an item. The declaration is the record, not its liveness (the driver's
    close step ends a session, and a completion afterwards must still see the model);
    the agent's LATEST session (by started_at) speaks last, and a newer model-less one
    supersedes older declarations. One definition, shared by `complete`, `gate record`'s
    author-family vet and what `recover` advises."""
    own = [s for s in st.sessions.values() if s.agent == agent]
    return max(own, key=lambda s: s.started_at).model if own else ""


#: How many of `complete`'s refusals the recovery advice names before it counts the rest.
_SHOWN_BLOCKERS = 3


def _landed_on_base(repo: Path, cfg: Config, it: Item, facts: RepoFacts | None = None) -> str:
    """The commit `merge` recorded when it is reachable from the base branch, else "".
    Checked against git, not the log: a recorded merge on a branch since rewound is not
    "on main"."""
    sha = it.merged_sha
    if it.gate_outcome("merge") != "passed" or not sha:
        return ""
    facts = facts or RepoFacts(repo)
    return sha if facts.on_base(sha, facts.base(cfg.worktree.base_ref)) else ""


def _note_landed(
    rec: Recovery,
    it: Item,
    state: State,
    cfg: Config,
    repo: Path,
    facts: RepoFacts | None = None,
    budget: _Budget | None = None,
    cache: dict | None = None,
) -> None:
    """An item whose merge gate is done and whose commit is on the base, with nothing left in
    its tree, needs COMPLETING, not releasing (Ba2eff5726b): `release` only returned it to the
    queue to be claimed and merged again. Says what `complete` still wants, if anything."""
    if rec.salvageable is not False or rec.adopted or it.terminal:
        return  # a finished item is owed nothing: `complete` would record it twice
    sha = _landed_on_base(repo, cfg, it, facts)
    if not sha:
        return
    if budget is not None and not budget.take_verdict():
        # A read-only view does not weigh the completion (dozens of git calls per item):
        # it says the item is merged and where the full answer is.
        rec.advice = (
            f"merged to the base ({sha[:9]}, merge gate passed); nothing left to salvage. "
            f"Finish it: `ddflow complete {it.id} --model <author model>`; "
            "`ddflow recover` says what `complete` still wants."
        )
        return
    # Resolved at call time: completion imports the gate stack, which imports this module
    # (a module-level import is a cycle; a deferred `import` statement is a ratchet breach).
    CM = importlib.import_module("..completion", package=__package__)

    # The holder's own model, standing in for the author's (`complete` judges reviewer
    # independence against it); whoever completes may not be the holder, so the advice says to
    # pass `--model`.
    model = open_session_model(state, rec.holder)
    v = CM.verdict(state, cfg, it.id, repo=repo, model=model, cache=cache)
    head = f"merged to the base ({sha[:9]}, merge gate passed); nothing left to salvage. "
    if v.may_complete:
        rec.advice = (
            head
            + f"Finish it: `ddflow complete {it.id} --model <author model>`"
            + (" (it also clears the lease)." if rec.kind == "expired_lease" else ".")
            + " (An advisory read: `complete` also runs the phase-suite and review checks.)"
        )
    else:
        rec.advice = (
            head
            + f"`ddflow complete {it.id}` is refused for now: "
            + "; ".join(b.split("\n")[0][:200] for b in v.blockers[: _leases._SHOWN_BLOCKERS])
            + (
                f" (+{len(v.blockers) - _leases._SHOWN_BLOCKERS} more)"
                if len(v.blockers) > _leases._SHOWN_BLOCKERS
                else ""
            )
            + f". Settle what `ddflow gate status {it.id}` shows, then "
            + f"`ddflow complete {it.id} --model <author model>`."
        )


def _branch_ahead(repo: Path, facts: RepoFacts, cfg: Config, branch: str) -> int:
    """Commits ``branch`` holds that the base lacks, three-valued like the rest of this
    module: N>0 unmerged · 0 the branch is gone or fully merged · -1 cannot be told.

    Asked only when the worktree is gone: the branch may still carry unmerged work, and
    "nothing to salvage" over it deletes real work (B5b1c6272c1). `W.branch_exists` answers
    only True/False and folds a git that could not run (code -1) into "absent", which would
    silently map an unanswerable probe to "empty"; ask git for the ref and read its exit
    code instead, so a missing branch (exit 1) is 0 and an unavailable git stays -1.
    """
    if not branch:
        return -1
    probe = G.run(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    if probe.ok:
        return G.commits_ahead(repo, facts.base(cfg.worktree.base_ref), branch)
    if probe.code == 1:  # rev-parse --verify: the ref is genuinely not there
        return 0
    return -1  # git ran but failed fatally (128) or could not run: unknown, never empty


def _gone_tree(
    rec: Recovery,
    repo: Path,
    cfg: Config,
    facts: RepoFacts,
    held: bool,
) -> None:
    """Fill the row for an item whose worktree path is gone.

    The tree is gone (a merge removed it), so `recover` must not name a path that no
    longer exists (B-recover-forgets-author-model): the row carries no worktree at all.
    But a gone TREE proves nothing about the BRANCH that carried it: `merge` (or an
    agent) removed the tree while the branch still held commits the base lacks, and
    reporting those "nothing to salvage" made cleanup propose deleting real work
    (B5b1c6272c1). Ask the branch before declaring it empty.

    The branch probe is two cheap git calls, not the per-tree `tree_work` the `view`
    budget caps, so it does not spend a `take_tree()` slot: spending one here would hide
    a PRESENT tree's real work behind a gone tree that was never "measured".
    """
    rec.worktree = ""
    ahead = _branch_ahead(repo, facts, cfg, rec.branch)
    if ahead < 0:
        # The branch could not be measured (none recorded, or git could not count): unknown
        # is never empty, so this must not read "nothing to salvage" (the budget path sets
        # `salvageable = None` for the same reason).
        rec.salvageable = None
        base = facts.base(cfg.worktree.base_ref)
        look = (
            f"`git -C {repo} log {base}..{rec.branch}`"
            if rec.branch
            else f"`git -C {repo} log {base}` (no branch was recorded to measure)"
        )
        rec.advice = (
            f"worktree is gone and its branch could not be measured — treat it as "
            f"containing work until you have looked: {look}. "
            f"It will NOT be swept automatically."
            + (f" `ddflow release {rec.item}` clears the claim." if held else "")
        )
        return
    if ahead > 0:
        rec.unmerged_commits = ahead
        rec.salvageable = True
        base = facts.base(cfg.worktree.base_ref)
        rec.advice = (
            f"the worktree is gone but its branch {rec.branch} holds {ahead} "
            f"unmerged commit(s) — resume it: "
            f"`git -C {repo} log {base}..{rec.branch}`"
            + " (`ddflow recover --apply` releases the claim automatically)."
            if held
            else "."
        )
        return
    rec.salvageable = False  # measured (the branch is gone or fully merged): genuinely empty
    rec.advice = "worktree is gone; nothing to salvage" + (
        f". `ddflow release {rec.item}` to clear the claim."
        if held
        else ", and no lease is held on it."
    )


def _stale_base_ref(wt: Path) -> str:
    """The worktree's own ``[worktree] base_ref`` when it is a CLI flag (``--local``),
    which the `base_ref` knob now refuses to load; empty when the tree is clean, has no
    config, or its config cannot be read (that last is a separate finding, never here)."""
    try:
        raw = read_toml(Path(wt) / ".ddflow" / "config.toml")
    except Exception:
        return ""
    value = (raw.get("worktree") or {}).get("base_ref", "")
    return value if isinstance(value, str) and value.startswith("-") else ""


def _measure_past_cap(
    rec: Recovery,
    cfg: Config,
    facts: RepoFacts,
    wt: Path,
) -> None:
    """Record a tree the view left past ``lease.scan_view_trees_max`` (its `git status`
    was never run) using ONLY the free batched signals. The unmerged count is not budgeted,
    so a tree the scan KNOWS holds unmerged commits is still reported as holding work; a
    HEAD the scan could not resolve is still "could not measure"; only a base-equal HEAD
    -- which could hide nothing but uncommitted files -- is the quiet "past the cap"
    unknown (still never swept: `salvageable` stays None)."""
    base = facts.base(cfg.worktree.base_ref)
    ahead = facts.ahead(wt, base)
    if ahead > 0:
        rec.unmerged_commits = ahead
        rec.salvageable = True
        rec.advice = (
            f"known to hold {ahead} unmerged commit(s) (counted past the cap; "
            f"`ddflow recover` weighs it fully): `git -C {wt} log {base}..HEAD`."
        )
        return
    if ahead == -1:
        # Same "could not measure" danger the uncapped path reports (a broken gitdir, a
        # missing HEAD), not the quiet cap note (Bfb4b6306d1).
        rec.salvageable = None
        rec.advice = (
            f"COULD NOT MEASURE this worktree (HEAD not resolved by the scan). Treat it "
            f"as containing work until you have looked: `git -C {wt} status` and "
            f"`git -C {wt} rev-parse HEAD`. It will NOT be swept automatically."
        )
        return
    rec.salvageable = None
    rec.budget_capped = True
    rec.advice = (
        f"past the measurement cap ({cfg.lease.scan_view_trees_max} trees): "
        f"`ddflow recover` measures every tree, or `git -C {wt} status` this one."
    )


def _note_stale_backlog(rec: Recovery, repo, wt, base, cfg) -> None:
    """Fill ``rec.behind``/``rec.code_behind`` (DX-orphan-auto-abandon): the behind vs
    code_behind split the abandon policy keys off. Asked only when the branch holds no
    merge-ready commits -- a merge-ready tree are never abandoned, and `drift.measure`
    counts the cheap `behind` with one rev-list before it ever lists commits, so a
    non-candidate never pays for the scan."""
    if rec.unmerged_commits == 0:
        rep = DRIFT.measure(repo, wt, base, cfg=cfg)
        rec.behind = rep.behind
        rec.code_behind = rep.code_behind


def _note_merge_back(rec: Recovery, repo, wt, base, cfg) -> None:
    """Fill ``rec.merge_back`` (B909a5afe72) for a tree that holds ONLY committed work: the
    resume-vs-restart verdict of folding the base back in, so the parked branch is resumed,
    restarted or abandoned on an answer. A dirty tree is not asked: the verdict reads refs, so
    it says nothing about uncommitted files, and that tree is salvaged by hand anyway."""
    if rec.unmerged_commits > 0 and rec.dirty_files == 0:
        rec.merge_back = BS.merge_back(repo, wt, base, timeout_s=cfg.locks.probe_timeout_s).verdict


def _measure(
    rec: Recovery,
    repo: Path,
    cfg: Config,
    facts: RepoFacts | None = None,
    budget: _Budget | None = None,
    capture_fence: bool = False,
) -> None:
    """Measure the worktree rather than trusting the item's recorded state.

    'Dirty' alone is NOT evidence of unshipped work — a dirty tree is just as often a
    superseded draft. So we report both halves (uncommitted files AND commits not on
    the base branch) and let the operator judge, with the diff command spelled out.

    Git access goes through ``worktree.py``, which owns it. This module briefly carried
    its own copy, and the copy drifted: its branch resolver fell back to the literal
    string ``"HEAD"`` where the real one falls back to the current branch name. On any
    repository whose default branch is not ``main`` or ``master`` that turned the
    unmerged-commit count into ``rev-list HEAD..HEAD`` = 0, so a tree holding unmerged
    work was reported "safe to remove" — the one error this function must never make.
    """
    # Never carry a captured identity into a later view or an early unmeasurable result.
    rec.head_sha = ""
    rec.dirty_digest = ""
    # Only an expired lease is still there to release. An orphan's lease is already
    # null, and telling someone to release it sends them to an exit 2 (B4f9019c0d7).
    held = rec.kind == "expired_lease"
    facts = facts or RepoFacts(repo)
    wt = W.load_path(repo, rec.worktree) if rec.worktree else None
    if not wt or not wt.exists():
        _gone_tree(rec, repo, cfg, facts, held)
        return
    if _no_git_entry(wt):
        _note_no_git(rec, wt, held)
        return
    rec.stale_base_ref = _stale_base_ref(wt)
    if budget is not None and not budget.take_tree():
        _measure_past_cap(rec, cfg, facts, wt)
        return
    base = facts.base(cfg.worktree.base_ref)
    tw = W.tree_work(wt, base, ahead=False)
    if tw.readable:
        tw = replace(tw, ahead=facts.ahead(wt, base))
    rec.dirty_files = len(tw.dirty) if tw.readable else -1
    rec.unmerged_commits = tw.ahead
    if rec.dirty_files < 0 or rec.unmerged_commits < 0:
        rec.salvageable = None
        rec.advice = (
            f"COULD NOT MEASURE this worktree (git returned "
            f"{tw.err or 'an error'!r:.80}). Treat it as containing work until "
            f"you have looked: `git -C {wt} status` and `git -C {wt} log {base}..HEAD`. "
            f"It will NOT be swept automatically."
        )
        return
    rec.salvageable = rec.dirty_files > 0 or rec.unmerged_commits > 0
    if budget is None or budget.trees is None:
        # Only the unbudgeted scans (`recover`, `sweep`) feed the abandon policy: the
        # drift measurement costs ~3 git processes per tree, which a read-only view
        # (`status`, `brief`) must not pay for every stale lease it lists.
        _note_stale_backlog(rec, repo, wt, base, cfg)
        _note_merge_back(rec, repo, wt, base, cfg)
    rec.advice = _measured_advice(rec, base, wt, held)
    if rec.merge_back and (note := BS.merge_back_note(rec.merge_back)):
        rec.advice += f" ({note})"
    _note_stale_base_ref(rec)
    _note_tree_fence(rec, repo, budget, capture_fence)


def _note_tree_fence(
    rec: Recovery, repo: Path, budget: _Budget | None, capture_fence: bool = False
) -> None:
    """Attach the safe-action fence only when a consumer authorized its capture."""
    if not capture_fence or (budget is not None and budget.trees is not None):
        return
    # Capture the fence as part of THIS full measurement, never during later plan attachment.
    rec.head_sha, rec.dirty_digest = TF.tree_snapshot(repo, rec.worktree, rec.branch)
    if rec.worktree and not rec.dirty_digest:
        rec.salvageable = None


def _measured_advice(rec: Recovery, base: str, wt, held: bool) -> str:
    """What to do with a measured tree, by what it holds: salvage only UNCOMMITTED work;
    unmerged COMMITS on a clean tree are a RESUME, never "INSPECT FIRST ... salvage"
    (B4e7c440b3d)."""
    if rec.dirty_files > 0:
        return (
            f"INSPECT FIRST — {rec.dirty_files} uncommitted file(s), "
            f"{rec.unmerged_commits} unmerged commit(s). "
            f"`git -C {wt} diff {base}` then salvage"
            + (f", then `ddflow release {rec.item} --note salvaged`." if held else ".")
            + (
                " The tree is adopted: the agent harness's own working tree, not "
                "ddflow's -- salvage from it and leave the tree to the harness."
                if rec.adopted
                else ""
            )
        )
    if rec.unmerged_commits > 0:
        return (
            f"{rec.unmerged_commits} unmerged commit(s) on the branch, no uncommitted "
            f"files — resume it"
            + (" (`ddflow recover --apply` releases the claim automatically)." if held else ".")
            + (
                " The tree is adopted: the agent harness's own working tree, not "
                "ddflow's -- leave the tree to the harness."
                if rec.adopted
                else ""
            )
        )
    if rec.adopted:
        return (
            "clean and fully merged, but adopted: this is the agent harness's own working "
            "tree, not ddflow's -- leave it to the harness. "
        ) + (
            f"`ddflow release {rec.item}` is all ddflow needs."
            if held
            else "No lease is held on it."
        )
    # `git worktree remove`, not `ddflow cleanup --apply`: that one removes EVERY
    # merged tree, a live agent's freshly claimed one included (B5a009b185a).
    return f"clean and fully merged — safe to remove: `git worktree remove {wt}`" + (
        f" then `ddflow release {rec.item}`." if held else " (no lease is held on it)."
    )


def _expiry_guard(log, cfg, repo, initial_state, original) -> Callable[[State, Item], bool]:
    """Build the final exact-state refusal for plain sweep's normal expire operation.

    All measurement happens through this module's existing single-tree scanner. The shared
    ``treefence`` comparisons are identical to services.recovery's plan-apply route, so the
    no-flags CLI cannot accidentally bypass a renewal/takeover/content fence.
    """
    owner = TF.claim_snapshot(initial_state.items[original.item].lease)
    tree = TF.tree_evidence(original)

    def refuse(state, item: Item) -> bool:
        lease = item.lease
        if lease is None or lease.expired_at or item.state == DONE:
            return True
        if foreign(lease, log.clone_id(create=False)):
            return True
        if TF.claim_mismatch(lease, owner, CLOCK.wall(), cfg.lease.grace_s):
            return True
        current = Recovery(
            item.id,
            lease.holder,
            "expired_lease",
            lease.worktree or item.worktree,
            branch=lease.branch or item.branch,
            adopted=item.adopted,
        )
        _measure(current, repo, cfg, capture_fence=True)
        return bool(TF.tree_mismatch(current, tree))

    return refuse


def sweep(
    log: EventLog, cfg: Config, repo: Path, *, apply: bool = False, state: State | None = None
) -> list[Recovery]:
    """Report recoverable state; with ``apply``, record expiry for an expired lease whose
    tree holds NO uncommitted files (``dirty_files == 0``). A dirty tree is never touched
    automatically, whatever the policy -- the knob controls convenience, not safety. A
    clean-of-dirty tree whose branch holds unmerged COMMITS is also expired: the release
    frees only the claim and the branch keeps the commits, so the item re-enters the
    ready/resume set (B4e7c440b3d)."""
    state = _fold(log) if state is None else state
    found = scan(log, cfg, repo, state=state, capture_fence=apply)
    if apply:
        for rec in found:
            # `dirty_files == 0` and `salvageable is not None` NOT `salvageable is False`:
            # None means "could not measure" and must never be swept, while unmerged commits
            # (branch work survives the release) must be expired, not parked (`not ...` is
            # True for None, which is how unknown became clean and how branch work got parked).
            if (
                rec.kind == "expired_lease"
                and rec.dirty_files == 0
                and rec.salvageable is not None
                and not rec.adopted
            ):
                # The fold keeps an expired lease on its item so recovery still reports
                # it; recording its expiry again every pass wrote 333 of 350 lease.expired
                # events as repeats (WF-lease-expired-once). One expiry per lease: a later
                # lease on the item starts with no `expired_at`.
                lease = state.items[rec.item].lease
                if lease is not None and lease.expired_at:
                    continue
                already_expired = bool(
                    state.items[rec.item].lease and state.items[rec.item].lease.expired_at
                )
                if expire(
                    log,
                    rec.item,
                    reason=f"swept: {rec.advice}",
                    refuse=_expiry_guard(log, cfg, repo, state, rec),
                ):
                    record_expiry_attempt(
                        log,
                        rec.item,
                        state.items[rec.item].lease.event,
                        fresh_expiry=not already_expired,
                    )
    return found
