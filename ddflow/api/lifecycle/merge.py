"""`merge`: landing an item's branch, and what it refreshes after.

Part of `ddflow.api.lifecycle`, which re-exports the public names defined here."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.proc import current_pid
from ...core import flow as F
from ...core import outcome as O
from ...infra import worktree as W
from ...services import ci as CI
from ...services import eventcommit as EC
from ...services import flow as FS
from ...services import gates as G
from ...services import identity as ID
from ...services import leasekeep as LK
from ...services import leases as LS
from ...services import mainwatch as MW
from ...services import merge_force as MF
from ...services import mergequeue as MQ
from ...services.ci import deferred_run as DR
from ...services.cleanup import (  # noqa: F401  (re-exported)
    dispose_tree,
    record_item_removed,
)
from ...services.gates import deferred_outcome as DO
from ...services.gates import measured as GM
from .._base import _load
from ..ci import check_after_merge
from ..schedule_tick import lazy as _schedule_tick
from ._common import _require
from .merge_landing import (
    _ci_fields,
    _commit_shards_before_merge,
    _dispose_tree,
    _failed_landing_outcome,
    _gate_blockers,
    _kept_reason,
    _patient,
    _record_landing,
    _refreshed_and_head,
    _release_at_merge,
    _say_awaiting,
    _say_pins,
    _scope_fields,
    _stranded_or_refusal,
    _when,
)
from .merge_mainred import _main_red_gate, _proof_gate, _target_moved, _with_main_bug
from .merge_records import (
    _record_forced,
    _record_moves,
    _record_reconciled,
    _spend_after_land,
)
from .merge_target import (  # noqa: F401  (the names this module's callers and tests still read here)
    _branch_to_land,
    _open_request,
    _open_request_outcome,
    _outside_globs,
    _what_to_land,
)


def _override(repo: Path, cfg, log, st, item: str, force: bool, approval: str, agent: str):
    """(assessment, stamp, pending, refusal): a configuration problem refuses first, then what
    `[merge].require_gates` makes of the unsettled gates.
    An agent's approval is only VALIDATED here (`MF.authorise` checks it without spending);
    ``pending`` names the id to spend via `MF.spend` once the git landing has landed, so a
    landing that fails on a conflict or hook does not consume a single-use approval
    (B527b0a518c). "" for a person's force and for a standing-policy answer (already consumed)."""
    bad = F.problems(cfg)
    if bad:
        return (
            None,
            None,
            "",
            O.refused("worktree.merged", "; ".join(bad), id=item, sha="", dirty=[]),
        )
    gates = MF.assess(repo, cfg, st, item)
    if not gates.refuses:
        return gates, None, "", None
    stamp, why, pending = MF.authorise(
        log, cfg, item, gates, force=force, approval=approval, agent=agent
    )
    if not why:
        return gates, stamp, pending, None
    return (
        gates,
        None,
        "",
        O.refused("worktree.merged", why, id=item, sha="", dirty=[], unmet_gates=list(gates.unmet)),
    )


def _landed_note(repo: Path, wt, landed_before: str, branch_head: str, r) -> str:
    """ "" for a clean merge; else the note `_landed_anyway` has for a failure that landed."""
    return "" if r.ok else _landed_anyway(repo, wt, landed_before, branch_head, r)


def _queued_by_holder(repo: Path, item: str, held) -> bool:
    """The merge queue's integrator lands an entry its own holder put in line: that request is
    the holder's consent to end their lease at the landing. Read off the queue itself, never
    off an argument a caller names: the entry must be the one the integrator is running now,
    queued by the lease's holder, and THIS process must be that integrator (the one that holds
    the integrator lock), so a peer landing in the same window is still refused."""
    entry = MQ.get(repo, item)
    if entry is None or entry.state != MQ.RUNNING or entry.agent != held.holder:
        return False
    running = MQ.holder(repo)
    return running is not None and running["pid"] == current_pid()


def _say_proof_comes_later(repo, cfg, st, item, target, say) -> None:
    """PR flow opens a request, it lands nothing: say when promiscuous will run the tests."""
    if cfg.merge.when_main_red != "promiscuous" or not say:
        return
    state = MW.current(repo, cfg, st, branch=target)
    if state.red and not MW.fixes_main(state, item):
        say(
            f"{state.line()}: a merge ddflow itself asks the forge for waits for a standalone "
            "run of the request's head; a person's merge on the forge is theirs"
        )


def _land(repo, cfg, wt, item: str, proof, message: str):
    """``(git's merge, None)``, or ``(None, refusal)`` when the target moved since the run.
    After a standalone run the commit that was run lands, not the branch's newer tip."""
    if proof is None:
        return W.merge(repo, cfg, wt, message=message), None
    target_sha = W.rev(repo, wt.base)
    if (moved := _target_moved(repo, item, wt.base, proof, target_sha)) is not None:
        return None, moved
    landing = replace(wt, branch=proof.source_sha)
    return W.merge(repo, cfg, landing, message=message, base_sha=target_sha), None


def _source(repo, cfg, st, it, target: str, branch: str, called_from, say):
    """What to land (`_what_to_land`), or why not -- a red working branch first, before
    any git action (DX-main-red-state: `hold` and a target that does not resolve)."""
    if (held_back := _main_red_gate(repo, cfg, st, it.id, target, say)) is not None:
        return held_back
    return _what_to_land(repo, cfg, st, it, target, branch, called_from)


def merge(  # noqa: PLR0913 -- each flag is a distinct refusal the caller may override, plus where it stands
    repo: Path,
    item: str,
    *,
    message: str = "",
    allow_dirty: bool = False,
    keep: bool = False,
    model: str = "",
    branch: str = "",
    called_from: Path | None = None,
    shell_cwd: Path | None = None,
    agent: str = "",
    allow_empty: bool = False,
    force: bool = False,
    approval: str = "",
    on_progress=None,
) -> O.Outcome:
    """Land an item's branch. The most consequential action in the package.

    ``sha`` in the result and in `worktree.merged` is the commit the base points at
    after the landing -- the merge commit, or the branch head on a fast-forward -- as
    the PR path records the forge's merge commit. It used to be the branch's head
    (B9f8019c521): a caller citing the merge cited a commit that is not the landing,
    and under a squash strategy is not on the base at all. That head is
    ``branch_head``.

    The item's tree is NOT removed when the caller stands in it (``called_from`` or
    ``shell_cwd``, the CLI process's own directory): deleting a shell's working
    directory makes its next `pwd` fail, and a harness that runs one after every
    command reported the landed merge as a failure (B1172da8c35).

    With `[flow].integration = "pr"` landing is a person's decision, so this opens (or
    updates) the request instead and parks the item in REVIEW; `pr sync` finishes it.
    Same verb either way, so an agent's loop does not change with the repository's
    merge policy.

    An item claimed WITHOUT a worktree has no branch of its own, so it lands the branch
    it was worked on: ``branch`` when named, else the one checked out in the linked
    worktree the caller stands in (`_branch_to_land`). That tree is borrowed, never
    removed. It used to refuse ("has no worktree to merge"), and the work was then
    landed by hand, outside the log -- no `worktree.merged`, no merge gate.
    """

    log, cfg, st = _load(repo, agent)
    it = _require(st, item, "worktree.merged", cfg.lease.grace_s, log.clone_id(create=False))
    if isinstance(it, O.Outcome):
        return it
    if (contested := LS.contest_refusal(it, "worktree.merged", "merged")) is not None:
        return contested  # B2809f4213b: before any git action
    held = LS.foreign_live_lease(log, cfg, item, caller=agent)
    if held is not None:
        # Bddda807b51: before any git action, like contest_refusal. The lease it ends at
        # merge is the current holder's, so a non-holder landing it would release the
        # holder's live lease and delete their worktree under a running process.
        who = held.holder
        return O.refused(
            "worktree.merged",
            f"cannot merge {item}: it is leased by {who} and the lease is live; "
            "merging releases their lease and removes their worktree. Ask them, wait "
            "for the lease to lapse, or release it first.",
            id=item,
            sha="",
            dirty=[],
        )
    if ID.is_agent(agent):
        held = LS.peer_live_lease(log, cfg, item, caller=log.agent_id)
        if held is not None and not _queued_by_holder(repo, item, held):
            # A same-clone peer agent's live lease: refuse like a foreign one (the
            # operator recovering a crashed agent's item is exempt -- not is_agent).
            who = held.holder
            return O.refused(
                "worktree.merged",
                f"cannot merge {item}: it is leased by {who} and the lease is live; "
                "merging releases their lease and removes their worktree. Ask them, "
                "wait for the lease to lapse, or release it first.",
                id=item,
                sha="",
                dirty=[],
            )
    if blocked := _gate_blockers(repo, cfg, st, item):
        # D-failed-review-gate (B85841c0846): landing work whose review failed and was
        # never re-reviewed ships it unreviewed; DX-skip-failed-gate: nor a failed ci.
        # Before any git action.
        return O.refused(
            "worktree.merged", f"cannot merge {item}: {blocked}", id=item, sha="", dirty=[]
        )
    target = FS.target(repo, cfg, it, st)
    borrowed = not it.worktree  # claimed --no-worktree: land the branch it was worked on
    source = _source(repo, cfg, st, it, target, branch, called_from, on_progress)
    if isinstance(source, O.Outcome):
        return source
    wt, dirty, outside = source
    stranded, refusal = _stranded_or_refusal(
        repo, cfg, st, it, wt, dirty, item, allow_dirty, allow_empty
    )
    if refusal is not None:
        return refusal
    # The require_gates check runs for EVERY integration mode (Bc6c07dfe52): under `pr` it
    # must still refuse (mode `refuse`) or name the unmet gates (mode `warn`) instead of
    # opening a request past them. An agent's approval is only checked here; the non-PR path
    # spends it after the git landing below actually landed.
    gates, forced_by, pending_approval, over = _override(
        repo, cfg, log, st, item, force, approval, agent
    )
    if over is not None:
        return over
    if cfg.flow.integration == "pr":
        _say_proof_comes_later(repo, cfg, st, item, target, on_progress)
        return _open_request_outcome(
            repo,
            cfg,
            log,
            it,
            wt,
            item,
            gates,
            forced_by,
            pending_approval,
            agent,
            borrowed=borrowed,
            message=message,
            model=model,
            dirty=dirty,
        )
    if stranded:
        return _record_stranded(
            repo, cfg, log, st, it, wt, item, gates, forced_by, pending_approval, agent=agent,
            borrowed=borrowed, keep=keep, outside=outside, dirty=dirty, callers=(called_from, shell_cwd),
            on_progress=on_progress,
        )  # fmt: skip
    # D-lease-lifecycle-automation: the merge keeps its own lease alive, so the agent needs no
    # heartbeat loop. Git's own steps are each bounded (a few minutes at most, hooks included),
    # so a renewal at the entry and one right before the landing cover the whole door; the
    # post-merge check ticks for itself (`check_after_merge`).
    renew = LK.renewer(log, cfg, it)
    renew()
    refreshed, branch_head = _refreshed_and_head(repo, cfg, wt, borrowed)
    # The commit above is the one that lands, so `promiscuous` runs it (and not whatever the
    # branch holds by the time the run ends) before any git action on the target.
    proof, unproved = _proof_gate(repo, cfg, log, st, it, item, wt.base, branch_head, on_progress)
    if unproved is not None:
        return unproved
    # The primary keeps its event shards uncommitted between doors; a branch that also
    # changes a shard (an older/newer copy of an agent's log) then makes git refuse the
    # merge with 'local changes would be overwritten', leaving the operator to hand-commit
    # a shard first (B6b7e47955e). Commit the shards HERE, before git merges, so they are
    # not the uncommitted work git refuses to overwrite.
    #
    # ``check_after_merge``'s ``since`` is "the base the merge started from" (ddflow/api/ci.py):
    # the target's HEAD before the landing's own shard commit, so the tripwire range is the
    # merge the caller asked for and not every file. Read it BEFORE EC.commit_at below, which
    # also moves the base by landing the event shards (B6b7e47955e); the range a caller saw
    # must not skip that commit and start from a base the caller never held (Be40e9c84d5).
    merge_since = W.rev(repo, wt.base)
    _commit_shards_before_merge(log, cfg, item)
    # Capture the pre-merge base AFTER the shard commit above, when one was made: that
    # commit moves the base (it lands the event shards on the primary), so a landing check
    # against a rev read before it would misread a refused git merge the shard commit caused
    # as "landed anyway". Under ff-only the helper commits nothing, so `landed_before` equals
    # `merge_since`: still the right read for `_landed_anyway`, just with no shard commit stepped.
    landed_before = W.rev(repo, wt.base)
    (on_progress or (lambda _line: None))(f"merging {wt.branch} into {wt.base} ...")
    renew()
    r, moved = _land(repo, cfg, wt, item, proof, message or f"merge {item}: {it.title}")
    if moved is not None:
        return moved
    landed_note = _landed_note(repo, wt, landed_before, branch_head, r)
    if (
        failed := _failed_landing_outcome(
            repo, cfg, log, it, wt, item, landed_note, r, borrowed=borrowed
        )
    ) is not None:
        return failed
    # What the base now points at: the landing. Falls back to the branch head only if
    # the base cannot be read back, which a merge that just succeeded makes unlikely.
    landed_after = W.rev(repo, wt.base)
    sha = landed_after or branch_head
    # Git has landed: from here every record outlasts a busy events lock (B352f5d8f05).
    log = _patient(log, cfg)
    _record_landing(
        log,
        item,
        wt,
        gates,
        borrowed=borrowed,
        outside=outside,
        sha=sha,
        branch_head=branch_head,
        landed_before=landed_before,
        landed_after=landed_after,
    )
    _record_reconciled(repo, cfg, log, it, item, landed_before, landed_after, branch_head)
    _record_moves(log, repo, item, landed_before, landed_after, sha)
    return _finish_merge(
        repo,
        cfg,
        log,
        st,
        it,
        wt,
        item,
        gates,
        forced_by,
        pending_approval,
        agent=agent,
        borrowed=borrowed,
        keep=keep,
        outside=outside,
        dirty=dirty,
        refreshed=refreshed,
        sha=sha,
        branch_head=branch_head,
        landed_note=landed_note,
        proof=proof,
        merge_since=merge_since,
        callers=(called_from, shell_cwd),
        on_progress=on_progress,
    )


def _record_stranded(
    repo: Path, cfg, log, st, it, wt, item: str, gates, forced_by, pending_approval: str, **kw
) -> O.Outcome:
    """Record a merge that git landed on an earlier run, which died before its outcome was
    written (B352f5d8f05): `worktree.merged` when absent, then the usual tail (merge gate,
    lease release, tree disposal, event commit). The landing is the branch tip as it stands
    on the target now; its pre-merge range is unknown, so no move or reconcile is derived."""
    log = _patient(log, cfg)
    sha = W.rev(repo, wt.base)
    branch_head = W.rev(repo, wt.branch)
    if not it.merged_sha:
        _record_landing(
            log, item, wt, gates, borrowed=kw["borrowed"], outside=kw["outside"], sha=sha,
            branch_head=branch_head, landed_before="", landed_after=sha,
        )  # fmt: skip
    note = (
        f"recorded by a re-run: {wt.branch} was already on {wt.base} when this merge ran and "
        "no merge outcome had been recorded (an earlier landing that did not finish recording)"
    )
    return _finish_merge(
        repo, cfg, log, st, it, wt, item, gates, forced_by, pending_approval,
        refreshed={}, sha=sha, branch_head=branch_head, landed_note=note, proof=None,
        merge_since=sha, **kw,
    )  # fmt: skip


def _back_merge_target(
    repo: Path, cfg, log, st, it, item: str, extra: str, source_sha: str, fallback_branch: str, say
) -> tuple[bool, str]:
    """Land ``source_sha`` (or ``fallback_branch``) into one hotfix back-merge target ``extra``,
    applying `[merge].when_main_red` against ``extra``'s own red state."""
    if cfg.merge.when_main_red != "promiscuous":
        if (held := _main_red_gate(repo, cfg, st, item, extra, say)) is not None:
            return False, f"{extra}: {held.reason}"
        br = W.merge_into(
            repo,
            cfg,
            extra,
            source_sha or fallback_branch,
            message=f"back-merge {item} into {extra}",
        )
        return br.ok, extra if br.ok else f"{extra}: {br.err or br.out}"
    extra_proof, unproved = _proof_gate(repo, cfg, log, st, it, item, extra, source_sha, say)
    if unproved is not None:
        return False, f"{extra}: {unproved.reason}"
    if extra_proof is None:
        br = W.merge_into(
            repo,
            cfg,
            extra,
            source_sha or fallback_branch,
            message=f"back-merge {item} into {extra}",
        )
        return br.ok, extra if br.ok else f"{extra}: {br.err or br.out}"
    if extra_proof.result == "deferred":  # only the primary landing records and schedules one
        return False, (
            f"{extra}: its whole suite would be left to the scheduled run, which a back-merge "
            "records nothing for; merge it by hand once its branch is green"
        )
    target_sha = W.rev(repo, extra)
    if (moved := _target_moved(repo, item, extra, extra_proof, target_sha)) is not None:
        return False, f"{extra}: {moved.reason}"
    br = W.merge_into(
        repo,
        cfg,
        extra,
        extra_proof.source_sha,
        message=f"back-merge {item} into {extra}",
        base_sha=target_sha,
    )
    return br.ok, extra if br.ok else f"{extra}: {br.err or br.out}"


def _finish_merge(  # noqa: PLR0913 -- the landing already cost each of these; the tail spends them
    repo: Path,
    cfg,
    log,
    st,
    it,
    wt,
    item: str,
    gates,
    forced_by,
    pending_approval: str,
    *,
    agent: str,
    borrowed: bool,
    keep: bool,
    outside,
    dirty,
    refreshed,
    sha: str,
    branch_head: str,
    landed_note: str,
    merge_since: str,
    callers,
    on_progress,
    proof=None,
) -> O.Outcome:
    """Everything after the landing is recorded: spend the approval, back-merge a hotfix,
    record the merge gate, run the post-merge check and commit the events."""
    # Spend an agent's approval only now, once the landing landed: a person's `--force` and
    # a standing-policy answer have no approval to spend (pending_approval == ""), and a
    # failed landing returned above before reaching here (B527b0a518c).
    forced_by = _spend_after_land(log, cfg, item, gates, forced_by, pending_approval)
    _record_forced(log, item, sha, gates, forced_by, agent)
    say = on_progress or (lambda _line: None)
    # A gitflow hotfix lands on production AND develop. A failure here is reported, not
    # rolled back: production has the fix, which was the urgent half.
    back_merged, back_failed = [], []
    landed_sha = proof.source_sha if proof else branch_head
    for extra in FS.back_merge_targets(repo, cfg, it, st, base=wt.base):
        ok, detail = _back_merge_target(
            repo, cfg, log, st, it, item, extra, landed_sha, wt.branch, say
        )
        (back_merged if ok else back_failed).append(detail)
    # After the back-merges: a hotfix whose back-merge failed still needs its files to retry.
    freed = _release_at_merge(log, cfg, item, back_failed)
    human_gate = GM.record_merge(
        log,
        cfg,
        repo,
        it,
        "passed",
        gates=G.load_gates(repo, cfg),
        tree=None if borrowed else wt.path,
        reason=landed_note,
        evidence={"sha": sha, "branch_head": branch_head, "branch": wt.branch},
    )
    _record_red_proof_deferral(log, cfg, repo, it, proof)
    removed_tree, kept_reason = _dispose_tree(
        repo, cfg, log, it, wt, borrowed=borrowed, keep=keep, callers=callers
    )
    kept_reason = _kept_reason(kept_reason, landed_note, back_failed)

    say(f"merged {item} into {wt.base} ({sha[:12]}); the merge is done and recorded")
    _say_awaiting(say, item, gates)
    say(_ci_notice(repo, cfg))
    ci_after = _with_main_bug(
        check_after_merge(repo, sha=sha, item=item, agent=agent, since=merge_since),
        repo,
        cfg,
        agent,
    )
    say(
        f"post-merge check finished ({ci_after.get('status', 'nothing to check')}); committing the event log"
    )
    _say_pins(repo, cfg, say)
    DR.tick_after_merge(
        repo,
        cfg,
        item,
        sha,
        CLOCK.wall(),
        say,
        # a ci partial awaiting the run, or a red-main proof that left the whole suite to it
        awaiting=DO.awaits_deferred_run(it) or getattr(proof, "result", "") == "deferred",
    )  # the scheduled whole-suite run
    # Last: the after-merge check may record a result of its own.
    _schedule_tick(repo, via="merge", agent=agent)  # lazy, never raises; its events ride the commit
    committed = EC.commit_at(log, cfg, "merge", f"merge {item}")
    return O.ok(
        "worktree.merged",
        id=item,
        **_ci_fields(ci_after),
        gate_states=gates.states,
        awaiting_gates=gates.awaiting(),
        forced=forced_by is not None,
        sha=sha,
        branch_head=branch_head,
        base=wt.base,
        dirty=list(dirty),
        worktree=str(wt.path),
        worktree_removed=removed_tree,
        kept_reason=kept_reason,
        back_merged=back_merged,
        pr="",
        branch=wt.branch,
        **_scope_fields(outside, listed=borrowed),
        # The merge gate is a person's to clear here; nothing was recorded for it.
        merge_gate_human=human_gate,
        lease_released=freed,
        **_when(refreshed, export_refresh=refreshed),
        **({"red_proof": proof.evidence()} if proof else {}),
        **committed,
    )


def _red_proof_deferred(it, proof) -> bool:
    """Whether the red-main proof left the whole suite to the scheduled run and the item's ci gate
    does not say so yet."""
    ci = it.gates.get("ci")
    return (
        getattr(proof, "result", "") == "deferred"
        and not DO.awaits_deferred_run(it)
        # only a ci that ran (passed, or was partial) becomes a deferred partial: an unavailable
        # or skipped one stays what it was, and the request store alone holds the deferral
        and ci is not None
        and ci.outcome in ("passed", "partial")
    )


def _record_red_proof_deferral(log, cfg, repo, it, proof) -> None:
    """Make a deferral that only the red-main proof knows durable: the item's ci gate becomes a
    deferred partial, the record the request store is rebuilt from, so a request lost with
    the local store (or a lock timeout) is found again. Never raises: it rides a merge."""
    if not _red_proof_deferred(it, proof):
        return
    try:
        GM.record_measured(
            log, cfg, repo, it, "ci", "partial",
            gates=G.load_gates(repo, cfg), reason=DO.REASON,
            evidence={
                "note": f"red-main proof: {proof.why}",
                "ci_scope": {"scope": "selected", "deferred": True, "red_proof": True},
            },
        )  # fmt: skip
    except (ValueError, OSError, TimeoutError):
        pass  # the request store still holds it; the merge is the act


def _ci_notice(repo: Path, cfg) -> str:
    """The line said before the post-merge check starts: what runs and which knobs bound it."""
    try:
        command, why = CI.main_command(repo, cfg)
        notice = (
            f"post-merge check starting: [ci].on_merge={cfg.ci.on_merge}, at most "
            f"{cfg.ci.timeout_s}s ([ci].timeout_s); a timeout is recorded unavailable, never "
            f"as a failure"
        )
    except Exception:  # a line of progress never stops a merge that has landed
        return "post-merge check starting"
    if not command:
        return f"post-merge check: nothing to run ({why or 'no CI command in this project'})"
    return notice


def _landed_anyway(repo: Path, wt: W.Worktree, landed_before: str, branch_head: str, r) -> str:
    """A note when git reported failure but the merge commit is on the base; else "".

    git can be killed at its timeout AFTER it committed: the post-merge hook, which runs
    inside `git merge`, takes minutes under load. Reporting that as a refusal left the
    merge gate failed for a branch the base already held, and the next `merge` said "no
    commits ahead" (B04bab3d1b3). The base having moved to a head that contains the branch
    is what happened, whatever git's exit status said.
    """
    if not r.attempted:
        return ""
    now = W.rev(repo, wt.base)
    # The head this run tried to land, not the branch ref: an item's tree can be ahead of it.
    contained = (
        bool(branch_head) and W.git(repo, "merge-base", "--is-ancestor", branch_head, wt.base).ok
    )
    if not now or now == landed_before or not contained:
        return ""
    how = "timed out" if r.timed_out else f"exited {r.code}"
    return (
        f"git {how} after the merge commit landed on {wt.base} ({now[:12]}): recorded as "
        f"merged, from what the base holds ({(r.err or r.out or '')[:200]!r})"
    )
