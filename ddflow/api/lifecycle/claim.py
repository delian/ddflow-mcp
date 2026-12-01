"""`claim`: lease an item and give it a worktree; the claim refusals.

Part of `ddflow.api.lifecycle`, which re-exports the public names defined here."""

from __future__ import annotations

import json
import time
from functools import partial
from pathlib import Path
from typing import Any

from ...config import csv_list
from ...core import globspec as GS
from ...core import outcome as O
from ...core import provenance as PV
from ...core.digest import content_digest
from ...core.model import ABANDONED, REVIEW, fold
from ...core.schedule import needs_tree, stale_package_globs
from ...infra import worktree as W
from ...infra.log._lock import AppendLockTimeout
from ...services import approval as AP
from ...services import branchsync as BS
from ...services import choices as CHO
from ...services import claimguards as GD
from ...services import leases as L
from ...services import observed_globs as OG
from ...services import pins_merge as PM
from ...services import ports as PT
from ...services import reprobundle as RB
from ...services import tree_bin as TB
from ...services import waiting as WG
from ...services.approvals import consume as CN
from ...services.approvals.canon import Canon
from ...services.guidance import inject as GI
from ...services.guidance import retrieve as RT
from ...services.lanes import owner as OW
from ...services.leaseclock import localize
from .._base import _load
from .._globwarn import hot_file_warnings, missing_globs
from ..reporting import new_reports
from ._claim_helpers import _apply_port, _bind_tree, _Bound, _undo_claim
from .claim_choice import _bug_default, _tree_choice, _widened
from .claim_line import _blocking_items, _join_line, _leave_line, _prior_lease, _with_notes
from .claim_submodules import _claim_warnings, _tree_check
from .claim_tree import (  # noqa: F401 -- `merge`, `heartbeat`, `operations` read them here
    _bring_local_files,
    _in_leased_tree,
    _is_items_tree,
    _recorded_tree,
    _tree_of,
    _worktree_held_by,
    callers_tree,
)
from .planning import alternatives_offer
from .sync import note_on_claim


def _merged_by(events, item: str) -> str:
    """The agent that most recently merged ``item``, "" if none.

    `worktree.merged` is the one record of a landing, and its event agent is who ran it. A
    re-claim of an item it did NOT merge is not a rework that merger asked for; the merger's
    own re-claim is (B-merged-uncompleted-claimable).
    """
    merger = ""
    for ev in events:
        if ev.kind == "worktree.merged" and ev.subject == item and ev.agent:
            merger = ev.agent
    return merger


def _state_refusal(log, claimed, events, item: str, force: bool) -> O.Outcome | None:
    """The early refusal of a claim of ``item`` -- in review, or merged-but-uncompleted and
    by a different agent -- or None.

    Both are "there is nothing for a claimer to do, however it got here": review has its
    reviewers, and a merged item not yet completed is the merge -> complete gap, where a
    second lane's re-claim would run `item.reworked` and clear the merger's gates
    (B-merged-uncompleted-claimable). ``--force`` (a deliberate rework) and the merger's own
    re-claim (also a rework, `_reopen_stale_merge` below) are not refused.
    """
    if claimed is None or force:
        return None
    if claimed.state == REVIEW:
        return O.refused(
            "item.claimed",
            f"{item} is in review ({claimed.pr.url if claimed.pr else 'its request'}); the "
            f"reviewers have it. `ddflow pr sync` brings it back if they request changes. "
            f"--force to take it back anyway.",
            id=item,
            alternatives=[],
        )
    if claimed.merged_sha and not claimed.terminal and log.agent_id != _merged_by(events, item):
        return O.refused(
            "item.claimed",
            f"{item} is merged ({claimed.merged_sha[:12]}) but not completed; it is not "
            f"fresh work for another agent to claim. `ddflow complete {item}` records it "
            f"(needs no lease). Re-claim as the merged lane, or `--force`, to rework it.",
            id=item,
            alternatives=[],
        )
    return None


def _reopen_stale_merge(log, claimed, item: str, tree_bound: bool = True) -> dict[str, str]:
    """A re-claim of an item that had already merged reopens that stale merge, or {}.

    Only a claim that binds a tree is a rework (``tree_bound``): one that binds none
    (`--no-worktree`, taken for bookkeeping) can produce no new commits for the item, so the merge
    and its gates stand (B5ca5c279af: it cleared them and `complete` refused).

    `merged_sha` (and the landing pair) survive a merge; a re-claim that binds a tree for
    new work is a rework, and leaving the old merge standing made `gate run` answer "merged,
    the merge removed its worktree" and record UNAVAILABLE over the new work while the
    merge gate still showed [x] (B-rework-of-merged-item-keeps-stale-merge). The claim
    writes `item.reworked`, which clears those and the item's gates, so the rework re-merges.
    """
    if claimed is None or not claimed.merged_sha or not tree_bound:
        return {}
    log.append("item.reworked", item, {"sha": claimed.merged_sha})
    return {
        "reopened_merge": (
            f"{item} had already merged ({claimed.merged_sha[:12]}); the re-claim reopened "
            f"it: merged_sha and the item's gates are cleared, so it re-merges from scratch."
        )
    }


def _restarted_abandoned(events, claimed, item: str) -> dict[str, str]:
    """A claim of an ABANDONED item restarts it, and says so (DG-abandon-restart).

    `abandon` records that work will not resume, yet a claim takes the item up again with no
    other ceremony: the revival is visible in the answer (`restarted_abandoned`: why it was
    abandoned and what stays on record), never silent, so a mistyped id is noticed."""
    if claimed is None or claimed.state != ABANDONED:
        return {}
    why = ""
    for ev in events:
        if ev.kind == "item.abandoned" and ev.subject == item:
            why = str(ev.data.get("reason") or "")
    return {
        "restarted_abandoned": (
            f"{item} was abandoned"
            + (f" ({why})" if why else "")
            + "; this claim restarts it. The abandon stays in the log. Wrong item? "
            f"`ddflow abandon {item} --reason ...` drops it again."
        )
    }


def claim(  # noqa: PLR0913 -- the door's own flags
    repo: Path,
    item: str,
    *,
    globs: str = "",
    note: str = "",
    force: bool = False,
    no_worktree: bool = False,
    called_from: Path | None = None,
    resources: str = "",
    agent: str = "",
    queue: bool = False,
    break_lease: bool = False,
    approval: str = "",
) -> O.Outcome:
    """`_claim_once`, and for an AGENT refused where `--force` would take it: the operator's
    approval of exactly that (verb claim.force) in place of the flag. `--approval request`
    files the request, the operator answers it in chat, `--approval ID` re-runs forced with the
    approval named in the lease note (RA-consume-sites-3)."""
    kw = {
        "globs": globs, "no_worktree": no_worktree, "called_from": called_from,
        "resources": resources, "agent": agent, "queue": queue, "break_lease": break_lease,
    }  # fmt: skip
    force = force and not _agent_marker_of(agent)  # B49fa10bbb1: an agent's route is --approval
    out = _claim_once(repo, item, note=note, force=force, **kw)
    if force or out.exit != O.REFUSED or not _names_claim_override(out.reason or ""):
        return out
    return _claim_by_approval(repo, item, out, approval, note, kw)


def _names_claim_override(reason: str) -> bool:
    """Whether a claim refusal names a route the approval gate can stand in for a person's
    `--force`: that flag itself, or an agent's `--approval request` (`_take_over` names the
    agent's route, never `--force`, which `claim()` drops for an agent). Before the second
    marker, a claim refused only for a foreign expired lease -- whose refusal names
    `--approval request` -- was swallowed: the request returned exit 3 with nothing filed
    (Be62e44611e)."""
    return "--force" in reason or "--approval request" in reason


def _correct_stale_package_globs(
    repo: Path, want: list[str] | None, claimed: Any
) -> tuple[list[str] | None, list[str]]:
    """The globs a claim is about to lease, with each stale package glob corrected, and one
    sentence per correction (B-stale-globs-after-split-wave).

    A module split into a package leaves open items declaring ``x.py`` where ``x/`` now is;
    a lease on ``x.py`` covers none of the package's files, so overlaps with another task
    editing those files go unseen. Claim corrects such a glob on the way in -- the lease and
    the item both take the package path -- instead of leasing a path that protects nothing.
    ``want`` is unchanged when nothing is stale; a git listing that could not run returns a
    note saying the check could not run (a check that could not run is said, never read as
    "nothing to correct").
    """
    globs = want if want is not None else list(claimed.globs if claimed is not None else [])
    if not any(g.endswith(".py") for g in globs):
        return want, []
    tracked = W.git_paths(repo, "ls-tree", "-r", "--name-only", W.default_branch(repo))
    if tracked is None:
        return want, ["stale package globs not checked: git could not list the tracked files"]
    stale = stale_package_globs(globs, tracked)
    if not stale:
        return want, []
    fixed = dict(stale)
    corrected = [fixed.get(g, g) for g in globs]
    return corrected, [
        f"{g!r} names the package {pkg} (its module was split into one); claimed as {pkg}"
        for g, pkg in stale
    ]


def _agent_marker_of(agent: str) -> str:
    """Why this claim is an agent's ("" for a person): only a person's `--force` is honoured."""
    return AP.agent_marker(agent)


def _claim_by_approval(repo: Path, item: str, refused: O.Outcome, approval: str, note: str, kw):
    if not AP.agent_marker(kw["agent"]):
        return refused  # a person has --force
    log, cfg, st = _load(repo, kw["agent"])
    it = st.items.get(item)
    lease = it.lease if it is not None else None
    state = content_digest(
        json.dumps({"state": it.state if it else "", "holder": lease.holder if lease else ""})
    )
    canon = Canon(verb="claim.force", agent=log.agent_id, item=item, state=state)
    if approval and approval != CN.REQUEST:
        # A real approval id: VALIDATE it but do NOT spend it yet (B6365c86730). The forced
        # claim may still refuse (a live lease overlap `--force` cannot break), and that refusal
        # must not spend the operator's single-use approval -- the use is recorded only once the
        # claim has actually landed.
        decision = CN.check(log, canon, approval, cfg=cfg)
        if not decision.ok:
            return O.refused(
                "item.claimed", f"{refused.reason}\n{decision.message}", id=item, alternatives=[]
            )
        stamp = decision.stamp
        why = f"{note} [operator approval {stamp['ask']} by {stamp['approved_by']} via {stamp['via']}]"
        out = _claim_once(repo, item, note=why.strip(), force=True, **kw)
        if not out.ok:
            return O.refused(
                "item.claimed",
                f"{out.reason}\nrefusing: the operator approval {stamp['ask']} was NOT consumed "
                "(the forced claim still refused); run again once it can land.",
                id=item,
                alternatives=[],
            )
        spent = CN.spend(log, canon, approval, cfg=cfg)
        if not spent.ok:
            # `check` validated this answer moments ago against this same pre-claim canon, so this
            # cannot fail in practice; a spend that does fail (a TTL lapse, a concurrent identical
            # spend) is surfaced in the answer rather than silently dropping the use.
            out.data["approval_not_consumed"] = spent.message
        return out
    # No id (a steering refusal, or a standing rule may answer) or `--approval request` files the
    # request: exactly the operator_gate path, whose standing-rule stamp may still auto-approve.
    decision = CN.operator_gate(log, cfg, canon, approval_id=approval, auto=False)
    if not decision.ok:
        return O.refused(
            "item.claimed", f"{refused.reason}\n{decision.message}", id=item, alternatives=[]
        )
    stamp = decision.stamp
    why = f"{note} [operator approval {stamp['ask']} by {stamp['approved_by']} via {stamp['via']}]"
    return _claim_once(repo, item, note=why.strip(), force=True, **kw)


def _no_globs_warning(globs: list[str], item: str, agent: str) -> list[str]:
    """The add-globs remedy for a successful claim that protects no files."""
    if globs:
        return []
    return [
        "The commit hook refuses files no glob covers; to cover yours: "
        f"ddflow --agent {agent} update {item} "
        "--add-globs <comma,separated or a JSON array -- the only notation a path "
        "holding a comma survives>"
    ]


def _bind_tree_safe(
    repo: Path,
    log,
    cfg,
    st,
    item: str,
    want,
    held_before: bool,
    called_from: Path | None,
    no_worktree: bool,
    holder: str,
) -> _Bound | O.Outcome:
    """Bind the worktree, rolling back a fresh lease if events.lock times out."""
    try:
        return _bind_tree(repo, log, cfg, st, item, want, held_before, called_from, no_worktree)
    except AppendLockTimeout as exc:
        # The lease is already committed; release it if we just acquired it so we do not
        # return could-not-run while holding a live lease. If even the release times out
        # (or the caller already held it), report the held lease instead of exiting 2
        # (B-claim-timeout-after-lease).
        if not held_before:
            try:
                _undo_claim(log, item, held_before, "claim timed out: could not bind worktree")
            except AppendLockTimeout:
                pass
            else:
                raise
        return O.failed(
            "item.claimed",
            f"lease is held by {holder}, but binding the worktree timed out on "
            f"events.lock ({exc}); re-run `ddflow claim {item}` to rebind.",
            id=item,
        )


def _record_started(log, cfg, item: str, timeout_notes: list[str]) -> None:
    """Record item.started and default choices in one transaction; best-effort on lock timeout."""
    try:
        with log.transaction():
            log.append("item.started", item, {})
            # The first branch made is where the branching model starts to matter: an unmade
            # choice is defaulted here, on the record, and followed from now on.
            CHO.adopt_defaults(log, cfg, ["model", "integration"])
    except AppendLockTimeout:
        timeout_notes.append(
            "events.lock contended after binding worktree: item.started was not recorded; "
            "lease and worktree are active."
        )


def _reopen_stale_merge_safe(
    log, claimed, item: str, tree_bound: bool, holder: str
) -> dict[str, str] | O.Outcome:
    """Reopen a stale merge; on lock timeout, fail honestly with the held lease rather than
    returning ok with merged_sha still set or exiting 2 (could-not-run)."""
    try:
        return _reopen_stale_merge(log, claimed, item, tree_bound)
    except AppendLockTimeout as exc:
        return O.failed(
            "item.claimed",
            f"lease is held by {holder}, but reopening the stale merge "
            f"({claimed.merged_sha[:12]}) timed out on events.lock ({exc}); "
            f"re-run `ddflow claim {item}` to record item.reworked.",
            id=item,
        )


def _note_on_claim_safe(repo: Path, item: str, wt, agent: str) -> None:
    """Auto-sync an existing tree on claim; skip rather than aborting on lock timeout."""
    try:
        note_on_claim(repo, item, wt, agent)
    except AppendLockTimeout:
        if wt is not None:
            wt.sync_note = "auto-sync: skipped (events.lock contended)"


def _attach_claim_warnings(
    out: O.Outcome,
    stand: Path,
    cfg,
    lz,
    stale_notes: list[str],
    notes: list,
    checked,
    agent_id: str,
    timeout_notes: list[str],
    bug_globs: list[str] | None,
) -> None:
    """Attach glob, timeout, and bug-glob warnings to a successful claim outcome."""
    warned = [
        *missing_globs(stand, cfg, lz.globs),
        *hot_file_warnings(cfg, lz.globs),
        *stale_notes,
        *_claim_warnings(notes, checked),
        *_no_globs_warning(lz.globs, out.data["item"], agent_id),
    ]
    if warned:
        out.data["glob_warnings"] = warned
    if timeout_notes:
        out.data["warnings"] = timeout_notes
    if bug_globs:
        out.data["globs_from_bug"] = bug_globs


def _claim_once(  # noqa: PLR0913 -- the door's own flags
    repo: Path,
    item: str,
    *,
    globs: str = "",
    note: str = "",
    force: bool = False,
    no_worktree: bool = False,
    called_from: Path | None = None,
    resources: str = "",
    agent: str = "",
    queue: bool = False,
    break_lease: bool = False,
) -> O.Outcome:
    """Acquire a lease and (optionally) bind a worktree. Exit 3 if refused.

    Refuses an item that is already looping when `[loops].on_detect = "block"`. That
    refusal is the only thing that actually stops an agent spinning: a warning in a report
    is read by a human later, while a refused claim is read by the agent now.
    """

    log, cfg, _ = _load(repo, agent)
    events = log.read_all()
    st = localize(fold(events, strict=False), log, time.time())
    claimed = st.items.get(item)
    no_worktree = no_worktree or (
        claimed is not None and not needs_tree(claimed)
    )  # `no-worktree` tag
    if (refused := _state_refusal(log, claimed, events, item, force)) is not None:
        return refused
    # One reader for every surface: a repeated flag's values, or a JSON array sent as one
    # string over MCP, read whole -- split on commas it was refused as mangled.
    want = GS.parse(globs) or None
    bug_globs = None
    if want is None and claimed is not None and not claimed.globs and not claimed.globs_declared:
        want, bug_globs = _bug_default(st, cfg, claimed, log.agent_id)  # its bug declared files
    # A holder re-claiming its own LIVE lease only renews it; a refusal below must not
    # then take away a lease the caller already had, with its tree full of work.
    prior, held_before = _prior_lease(st, cfg, item, log.agent_id)
    if held_before:
        want = _widened(want, prior, claimed)
    want, stale_notes = _correct_stale_package_globs(repo, want, claimed)
    early, notes = _early_refusal(
        repo, cfg, events, st, item, want, log.agent_id, force=force, held_before=held_before
    )
    if early is not None:
        return _refused_early(log, cfg, item, want, queue, early, notes)
    broke: list = []
    # The owner record, written under the grant's own lock hold (Bd7bb244b65); the control
    # session is read here, before the lock: it walks the process tree.
    own = partial(OW.record_claim, log, cfg, log.agent_id, OW.current_instance(cfg), dated=True)
    lz = _acquire(
        repo,
        log,
        cfg,
        st,
        item,
        want,
        prior,
        note,
        force,
        resources,
        agent,
        queue,
        {"break_lease": break_lease, "broke": broke, "granted": own},
    )
    if isinstance(lz, O.Outcome):
        return lz

    _leave_line(repo, log.agent_id, item)
    bound = _bind_tree_safe(
        repo, log, cfg, st, item, want, held_before, called_from, no_worktree, lz.holder
    )
    if isinstance(bound, O.Outcome):
        return bound
    wt = bound.wt
    checked = _tree_check(cfg, item, wt)
    if isinstance(checked, O.Outcome):  # an unusable submodule: undone, the tree kept
        _undo_claim(log, item, held_before, "claim refused: submodule not initialised")
        return checked
    _bring_local_files(repo, cfg, wt)
    _note_on_claim_safe(repo, item, wt, agent)  # a bound existing tree may lag its base (auto_sync)
    if wt is not None:  # a pin file merges through its driver in the tree an agent works in
        PM.ensure_driver(Path(wt.path), cfg)
    timeout_notes: list[str] = []
    _record_started(log, cfg, item, timeout_notes)
    target_item = st.items.get(item)
    port = _apply_port(repo, cfg, log, st, item, target_item, wt, bound.ours)
    # A REBOUND or ADOPTED tree is the resume path (its branch, and whatever work it still
    # holds, is kept): fold this back into the answer as the `merge_back` verdict, so the
    # resuming lane decides resume-vs-restart on an answer, not judgement (B909a5afe72).
    merge_back = _resume_merge_back(repo, cfg, wt, bound)
    out = _claimed(
        cfg, st, item, lz, bound, port, target_item, called_from or repo, broke, merge_back
    )
    # The reader of a bug's fix task starts from how the bug was seen: the repro bundle goes
    # into the claim's guidance HERE (one surface for every reader), not in a surface hook --
    # so MCP and `--json` claims lead with it too, not just the CLI (DX-bug-repro-gate-and-mcp).
    # `out.data["item"]` is the item actually claimed (the fix task; `claim <bug id>` resolves
    # to it in the surface before `_claim_once`), the same value the old surface hook used.
    out = RB.lead_with(out, repo, events, out.data["item"])
    # A re-claim of an already-merged item reopens its stale merge, recorded only once the
    # claim has otherwise succeeded: nothing after this point can refuse it, so a refusal
    # never strands the item half-reopened (B-rework-of-merged-item-keeps-stale-merge).
    reopened = _reopen_stale_merge_safe(log, claimed, item, wt is not None, lz.holder)
    if isinstance(reopened, O.Outcome):
        return reopened
    out.data.update(reopened)
    out.data.update(_restarted_abandoned(events, claimed, item))
    # A glob the item declares lives on the item's own branch, not the primary's: a re-claim
    # that rebinds to the item's recorded tree must check THAT tree, or a file committed on the
    # branch but missing (or moved) on main warns that it does not exist
    # (B-claim-glob-warning-ignores-item-tree).
    stand = Path(wt.path) if wt is not None else repo
    _attach_claim_warnings(
        out, stand, cfg, lz, stale_notes, notes, checked, log.agent_id, timeout_notes, bug_globs
    )
    out.data.update(OG.claim_fields(st, cfg, item, repo))
    out.data.update(_paused_fields(target_item))
    return _with_notes(out, notes)


def _paused_fields(it) -> dict[str, Any]:
    """What the agent that paused this item left for whoever takes it, {} when nothing: the
    claim repeats the brief's note, for a caller that claimed without reading one."""
    if it is None or not it.paused:
        return {}
    p = it.paused
    note = PV.fence("note", it.id, p["note"], PV.Origin(PV.AGENT, p["by"]))
    return {"paused": {**p, "note": note}}


def _resume_merge_back(repo: Path, cfg, wt, bound: _Bound) -> str:
    """The `merge_back` verdict for a REBOUND or ADOPTED tree (the resume path), "" elsewhere.

    That tree's branch, and whatever committed work it still holds, is kept on the claim, so
    folding the base back into it only succeeds when the base merges cleanly: the verdict
    (`up_to_date` | `superseded` | `clean` | `conflicts:<n>` | `unavailable`) lets the
    resuming lane decide resume-vs-restart on an answer, not judgement (B909a5afe72)."""
    if wt is None or not (bound.rebound or bound.was_adopted):
        return ""
    return BS.merge_back(
        repo, Path(wt.path), wt.base or W.default_branch(repo), timeout_s=cfg.locks.probe_timeout_s
    ).verdict


def _claimed(
    cfg,
    st,
    item,
    lz,
    bound: _Bound,
    port,
    target_item,
    stands: Path,
    broke,
    merge_back: str = "",
) -> O.Outcome:
    """The success answer of a claim: the lease, the tree and what governs the item."""
    wt = bound.wt
    tags = target_item.tags if target_item is not None else ()
    guidance = RT.retrieve(
        cfg,
        st,
        globs=lz.globs,
        tags=tags,
        text=f"{target_item.title} {target_item.body}" if target_item is not None else "",
        budget=GI.door_budget(cfg),
        heading="## Guidance that governs this item",
    ).text
    return O.ok(
        "item.claimed",
        # Only when something governs the item: the key is absent otherwise, as it always was.
        **({"guidance": guidance} if guidance else {}),
        **({"merge_back": merge_back} if merge_back else {}),
        port=port,
        port_advice=TB.with_advice(PT.advice(port, item) if port else "", wt),
        item=item,
        holder=lz.holder,
        worktree=str(wt.path) if wt else "",
        branch=wt.branch if wt else "",
        adopted=bound.was_adopted
        if bound.rebound
        else bool(wt and not wt.created and not bound.ours),
        rebound=bound.rebound,
        # Whether the caller already stands in the tree it was given: a rebound tree
        # is usually somewhere else, and the caller has to be told to go there.
        here=bool(wt and _tree_of(stands) == Path(wt.path).resolve()),
        ttl_s=cfg.lease.ttl_s,
        heartbeat_s=cfg.lease.heartbeat_s,
        base=wt.base if wt else "",
        # What the lease now covers, so the caller need not read the log to learn it
        # (Bb3cb64444e: ten --globs flags recorded none, and nothing said so).
        globs=list(lz.globs),
        broke=broke,
        sync_warn=wt.sync_note if wt else "",
        tree=_tree_choice(cfg, bound),
    )


def _acquire(  # noqa: PLR0913, PLR0917 -- the claim's own fields
    repo: Path,
    log,
    cfg,
    st,
    item: str,
    want,
    prior,
    note,
    force,
    resources,
    agent="",
    queue=False,
    brk=None,
):
    """The lease for ``item``, or the refusal (an `Outcome`) naming who holds it."""
    try:
        return L.acquire(
            log,
            cfg,
            item,
            globs=want,
            note=note,
            force=force,
            resources=csv_list(resources) or None,
            agent=agent,
            offer=alternatives_offer(repo, log, cfg),
            **(brk or {}),
        )
    except L.LeaseError as exc:
        reason = str(exc)
        if exc.alternatives:
            reason += "\n\nYou could take instead: " + ", ".join(exc.alternatives)
        own = prior if prior is not None and prior.holder == exc.holder else None
        lapsed = own is not None and not own.live(time.time(), cfg.lease.grace_s)
        if exc.holder and exc.holder != log.agent_id and not lapsed:
            _join_line(
                repo,
                cfg,
                log.agent_id,
                item,
                _blocking_items(st, cfg, item, want, log.agent_id),
                str(exc),
            )
            # The refusal is the moment an agent decides between idling, polling and
            # asking a person. None of the three is needed when the block is a live
            # holder: `wait` wakes it when that holder lets go. Not for an EXPIRED lease,
            # which `wait` refuses at once -- that one is `recover`'s.
            reason += _record_waiting(log, cfg, item, want, queue)
            reason += (
                f"\n\nOr `ddflow wait --item {item}`: it sleeps until {exc.holder} lets "
                f"go and returns the moment the item can be claimed."
            )
        return O.refused("item.claimed", reason, id=item, alternatives=list(exc.alternatives or []))


def _record_waiting(log, cfg, item: str, want, queue: bool) -> str:
    """A claim refused for a live lease, or queued behind a waiter, is recorded as waiting (`services.waiting`): it
    returns at once, holding nothing. The sentence it adds to the refusal."""
    with log.transaction():
        now = time.time()
        st = localize(fold(log.read_all(), strict=False), log, now)
        it = st.items.get(item)
        if it is None:
            return ""
        globs = list(want if want is not None else it.globs)
        rec = WG.register(log, cfg, st, item, log.agent_id, globs, now, queue=queue)
    if rec is None:
        return ""
    # An item blocked by its OWN lease is not waiting for itself: another agent holds it.
    who = ", ".join(
        f"its lease held by {o['holder']}" if o["item"] == item else f"{o['item']} ({o['holder']})"
        for o in rec["on"]
    )
    return f"\n\nRecorded: {item} is waiting for {who}."


def _new_report_count(st, item: str) -> int:
    """Reports on `item` since its lease was taken (additions and records linked to it)."""

    it = st.items.get(item)
    if it is None or it.lease is None:
        return 0
    return new_reports(st, item, it.lease.acquired_at)["count"]


def _refused_early(
    log, cfg, item: str, want, queue: bool, early: O.Outcome, notes: list
) -> O.Outcome:
    """A guard's refusal, with the notes of the guards before it; in line behind a waiter is
    a wait too."""
    if early.data.get("queued_behind"):
        _record_waiting(log, cfg, item, want, queue)
    return _with_notes(early, notes)


def _early_refusal(
    repo: Path, cfg, events, st, item: str, want, me: str, *, force: bool, held_before: bool
) -> tuple[O.Outcome | None, list]:
    """``(refusal, notes)``: a claim turned away before it asks for the lease: the first claim guard that refuses
    (`services/claimguards`: looping, queued behind a waiter, files reserved for one in line, and
    whatever a feature registers in its own `claim_guard_*.py`)."""
    return GD.run(
        GD.ClaimContext(repo, cfg, events, st, item, want, me, force=force, held_before=held_before)
    )
