"""The landing and recording helpers behind `merge` (Bf157c33ba2).

Split out of `merge.py` so no one area module grows back into a monolith:
`merge.py` keeps the public `merge()`, the PR/branch path and the names several
tests monkeypatch on `ddflow.api.lifecycle.merge`; this module holds the landing
refusals and the shared recording helpers (`_landing_refusal`, `_record_landing`,
`_failed_landing_outcome`, `_dispose_tree`, ...)."""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...config import Config
from ...core import outcome as O
from ...infra import worktree as W
from ...infra.log._lock import AppendLockTimeout
from ...services import eventcommit as EC
from ...services import flow as FS
from ...services import gates as G
from ...services import leases as LS
from ...services import merge_force as MF
from ...services import mergequeue as MQ
from ...services import pause_note as HO
from ...services import pins_dirt as PD
from ...services import pins_merge as PM
from ...services import pins_refresh_main as PRM
from ...services.ci import wide_change as WC
from ...services.ci.scratch import merge_tree
from ...services.ci.types import CANNOT_MERGE
from ...services.cleanup import dispose_tree, stands_in
from ...services.completion import review_fresh as RF
from ...services.gates import failed_review as GO
from ...services.gates import measured as GM
from ...services.gates import stale_head as SH
from ...services.gates.evidence import _is_ancestor, head_of, normal_fingerprint
from ...services.pins import load_recipes, pin_files
from ...services.pins import regenerate as regenerate_pins
from .merge_refresh import _refresh_documents


class _PatientLog:
    """The event log as the records AFTER a landing see it (B352f5d8f05).

    Git has already moved the target, so a record that dies on a busy events lock leaves a
    landed merge with no outcome. Its `append` retries the lock for at most
    `[lease].record_lock_wait_s` in total (the gate record's own bound,
    `hand_approve._append_outcome`) and then raises as before, so the wait is bounded and
    its stop is the same `AppendLockTimeout`. Every other attribute is the real log's."""

    def __init__(self, log: Any, wait_s: int) -> None:
        self._log = log
        self._wait_s = wait_s

    def __getattr__(self, name: str) -> Any:
        return getattr(self._log, name)

    def append(self, kind: str, subject: str, data: Any = None, **kw: Any) -> Any:
        """The real append, every argument kept, its busy lock retried until the budget is spent."""
        if "lock_timeout_s" in kw or self._wait_s <= 0:
            return self._log.append(kind, subject, data, **kw)
        deadline = CLOCK.monotonic() + self._wait_s
        while True:
            left = max(0.0, deadline - CLOCK.monotonic())
            try:
                return self._log.append(kind, subject, data, lock_timeout_s=left, **kw)
            except AppendLockTimeout:
                if deadline - CLOCK.monotonic() <= 0:
                    raise


def _patient(log: Any, cfg: Any) -> Any:
    """``log`` wrapped so its appends outlast a busy events lock (`_PatientLog`)."""
    return _PatientLog(log, cfg.lease.record_lock_wait_s)


def _landed_unrecorded(repo: Path, it, wt: W.Worktree) -> bool:
    """True when this item's branch is already on its target and no merge gate outcome says so:
    a merge that landed and died before it recorded (B352f5d8f05). A branch that never moved
    off its fork point is merely empty, not landed, so it still refuses."""
    if (
        it.gates.get("merge") is not None
    ):  # any recorded outcome stands; only an absent one is recovered
        return False
    head = W.rev(repo, wt.branch)
    if not head or not it.base_sha or head == it.base_sha:
        return False
    # The item's own footprint: a gate it recorded on exactly this tip. A branch reset or
    # recycled to a commit the target already holds has none, so it is merely empty.
    if not _gated_at(repo, it, head):
        return False
    return W.is_merged(repo, wt.branch, wt.base)


def _gated_at(repo: Path, it, head: str) -> bool:
    """Is ``head`` consistent with the commits ``it``'s own gates were recorded on?

    True when a gate recorded its evidence on ``head`` itself (the strongest footprint: the
    item's own gates saw exactly this tip, whatever else was rewritten before), or when no gate
    named a commit at all (gates off, or a landing forced past them: nothing can say otherwise).
    Otherwise every commit a gate named beyond the fork point `it.base_sha` (the item's OWN
    commits; a gate run before the first commit says nothing) must be in ``head``'s history, and
    at least one must exist. A gate naming an own commit the branch no longer holds, or only
    pre-commit gates, mean the branch was reset or recycled since, which is how a branch
    holding nothing of the item's differs from the one that landed. Git that cannot tell
    (None) never authorises."""
    named_at = []
    for rec in it.gates.values():
        was = normal_fingerprint(((rec.evidence if rec else None) or {}).get("tree_sha", "") or "")
        if at := head_of(was):
            named_at.append(at)
    if any(head.startswith(at) for at in named_at):
        return True
    named, own_found = bool(named_at), False
    for at in named_at:
        behind = _is_ancestor(repo, at, it.base_sha)
        if behind is None:
            return False  # git could not place the commit: it never authorises
        if behind:  # at or behind the fork point
            continue
        if _is_ancestor(repo, at, head) is not True:
            return False  # an own commit the branch does not hold, or git could not tell
        own_found = True
    return own_found or not named


def _say_pins(repo: Path, cfg: Any, say: Any) -> None:
    """Say which pins the merge left stale or never re-recorded."""
    for line in PM.merge_lines(PM.merge_report(repo, cfg)):
        say(line)


def _release_at_merge(log, cfg, item: str, back_failed: list[str]) -> bool:
    """End the item's lease now that its merge is recorded (LK-release-at-merge): the files
    are free for a waiter, whose `wait` reads the release as ready, and `complete` needs no
    lease. Kept when `[lease].release_at_merge` is off or a hotfix back-merge failed (it needs
    its files to retry). Only reached after a landing, so a failed merge keeps the lease."""
    return not back_failed and cfg.lease.release_at_merge and LS.release(log, item, note="merged")


def _wrong_base(st, it, wt, remote_base: str, item: str) -> O.Outcome | None:
    """A refusal when the branch was forked from one line's base and would land on another's,
    carrying the first line's history along (RESEARCH R17 review)."""
    if it.base and it.base not in (wt.base, remote_base) and FS.stacked_on(st, it) is None:
        return O.refused(
            "worktree.merged",
            f"{item}'s branch was forked from {it.base!r} but would land on {wt.base!r}. "
            f"Merging would carry {it.base}'s history into {wt.base}. Re-file the work on "
            f"the line it was forked for, or port it.",
            id=item,
            sha="",
            dirty=[],
        )
    return None


def _when(cond: Any, **fields: Any) -> dict[str, Any]:
    """``fields`` when ``cond`` is truthy, else nothing: an optional part of a result."""
    return fields if cond else {}


def _kept_reason(kept: str, landed_note: str, back_failed: list[str]) -> str:
    """Why the tree was kept and what went wrong after the landing, as one line."""
    failed = ("back-merge FAILED into " + ", ".join(back_failed)) if back_failed else ""
    return "; ".join(filter(None, [kept, landed_note, failed]))


def _say_awaiting(say, item: str, gates) -> None:
    """Say which gates the landing left unsettled (`[merge].require_gates`)."""
    if gates.open:
        say(MF.warning(item, gates))


def _ci_fields(ci_after: dict) -> dict:
    """`ci` is kept for readers of the old key; it is the BASE's post-merge check, never the ci
    gate (Bb55340e14b): `gate_states` has the gate."""
    return {"ci": ci_after, "post_merge_check": ci_after} if ci_after else {}


def _commit_shards_before_merge(log, cfg, item: str, branch: str = "", base: str = "") -> None:
    """Commit the primary's uncommitted event shards before the git merge, unless the
    strategy is a fast-forward: landing them on the target drifts it past the branch's fork
    and makes ``git merge --ff-only`` report diverged branches instead of landing
    (B83b4102c08). For ff-only the shards are committed after the landing, on the
    fast-forwarded target, by the post-merge `commit_at` in `merge`.

    Under `commit_events_scope = own` the commit takes the lane's own shard and every shard the
    branch changes too: git refuses the merge over a changed shard the primary holds
    uncommitted, whoever owns it. Its title says "before": the merge may still fail, and a
    commit titled as the landing misled whoever looked for it (2026-12-24)."""
    if cfg.worktree.merge_strategy != "ff-only":
        shards = EC.branch_shards(log.root, base, branch) if branch and base else frozenset()
        EC.commit_at(log, cfg, "merge", f"before merging {item}", also=shards)


def _gate_blockers(repo: Path, cfg, st, item: str, *, force: bool = False, agent: str = "") -> str:
    """The first blocker that stops ``item`` landing whatever its tree is, or "": a failed review,
    then a FAILED check. With ``force`` the check is left to `MF.authorise`, which weighs the
    override."""
    found = GO.failed_review_blockers(st, cfg, item, G.load_gates(repo, cfg))
    if found or force:
        return (found or [""])[0]
    return MF.failed_refusal(cfg, st.items[item], agent)


def _filers(repo: Path, st, item: str) -> list[str]:
    """Whose pin requests bear on ``item``: its lease holder and the agent that released it to
    the merge queue (Bfc85d019fe: a release ends the lease, the entry keeps its lane; a later
    holder does not hide it)."""
    it = st.items.get(item)
    who = [it.lease.holder] if it is not None and it.lease else []
    who += [e.lane for e in MQ.live(repo) if e.item == item and e.released]
    return [w for w in dict.fromkeys(who) if w]


def _pending_asks(repo: Path, cfg, st, item: str) -> str:
    """`[merge].pending_asks = refuse` (B978b46ac45): why ``item`` cannot land while a person
    still owes it an answer, or ""."""
    if cfg.merge.pending_asks != "refuse":
        return ""
    who, now = _filers(repo, st, item), CLOCK.wall()
    by = {q: w for w in who for q in HO.pending_pin_requests(st, w, now)}
    pins = sorted(f"{q}: {w}'s pin re-record" for q, w in by.items())
    asks = sorted({*HO.pending_approvals(st, item, now), *by})
    if not asks:
        return ""
    whose = f" ({', '.join(pins)}, not yet answered)" if pins else ""
    return (
        f"{len(asks)} request(s) to a person that bear on it are unanswered: "
        f"{', '.join(asks)}{whose}. "
        f"Ask them in chat (`ddflow approvals ask {asks[0]}`), then `ddflow wait --approval "
        f"{asks[0]} --timeout 90` hands you the answer; a request of yours that no longer "
        f"matters: `ddflow approvals withdraw {asks[0]}`. Then merge ([merge].pending_asks = "
        f"off turns the check off)."
    )


def _wide_change_blocker(repo: Path, cfg, st, item: str, wt: W.Worktree) -> str:
    """Why a wide change (`services.ci.wide_change`) cannot land yet: its ci gate has not
    judged the whole suite, whatever the item's pipeline holds (the project opted in). That the
    pass is about this head is `[merge].fresh_gates`' check."""
    if WC.judged_whole(st.items[item].gates.get("ci")):
        return ""
    wide = WC.why_wide(cfg, wt.path, wt.base)
    if not wide:
        return ""
    return (
        f"a wide change needs one whole-suite run before it merges: {wide}. Run it on the "
        f"final commit with `ddflow gate run {item} ci --full`, then merge."
    )


def _stale_gate_refusal(
    repo: Path, cfg, st, item: str, wt: W.Worktree, rechecked: bool | tuple[str, ...] = False
) -> O.Outcome | None:
    """The refusal for an item that is not what its record says, or None. `[merge].pending_asks`
    first (a person's answer is owed), and with it `[merge].stale_gate_evidence = refuse`
    (Bd6e420f545, B978b46ac45): a `fresh_gates` outcome that is not about the branch about to
    land (``wt.branch``, the one `_what_to_land` resolved, so a branch inferred from the
    caller's tree counts too). ``rechecked`` excuses the command gates only: reviews and
    requests are not re-run by a landing that re-ran ci."""
    found = [why] if (why := _pending_asks(repo, cfg, st, item)) else []
    if why := _wide_change_blocker(repo, cfg, st, item, wt):
        found.append(why)
    if cfg.merge.stale_gate_evidence == "refuse":
        fresh = SH.fresh_gates(repo, cfg)
        found += SH.stale_gate_blockers(
            repo,
            cfg,
            st,
            item,
            wt.branch,
            wt.base,
            reviews=lambda head: RF.stale_reviews(
                repo, cfg, st, st.items[item], wt.path, head, fresh, wt.base
            ),
            rechecked=rechecked,
        )
    if not found:
        return None
    why = " Also: ".join(found)  # all of them, so one call says what holds it
    return O.refused("worktree.merged", f"cannot merge {item}: {why}", id=item, sha="", dirty=[])


def _landing_refusal(
    repo: Path, cfg, st, it, wt: W.Worktree, dirty, item: str, allow_dirty: bool, allow_empty: bool
) -> O.Outcome | None:
    """None when the tree and branch can land; else the refusal that stops the landing.

    The four refusals every landing must pass before git acts: an unreadable tree, an
    uncommitted one (without --allow-dirty), a branch with nothing to land (without
    --allow-empty), and a branch forked from the wrong base.
    """
    if W.unreadable(dirty):
        # Not a file list: git could not read the tree at all. Commit-or---allow-dirty is
        # the wrong advice, and --allow-dirty must not land a tree nobody can see
        # (Bb2f7566528). `dirty` stays a list of paths.
        return O.refused(
            "worktree.merged",
            f"could not read the worktree {wt.path}: {dirty[0][len(W.UNREADABLE) :]}. "
            f"Repair it (its .git file, permissions) or `ddflow recover`; nothing was "
            f"merged.",
            id=item,
            dirty=[],
            # Unknown, not clean: as `outside_globs_unknown`, so a caller reading `dirty`
            # alone never takes an unread tree for an empty one.
            dirty_unknown=True,
            path=str(wt.path),
        )
    if dirty and not allow_dirty:
        # LISTED, not just counted: half the time these are build artefacts the project
        # forgot to gitignore, and half the time they are a source file the agent never
        # `git add`-ed -- which would be silently dropped from the merge. The caller can
        # only tell which by seeing the names.
        return O.refused(
            "worktree.merged",
            f"{len(dirty)} uncommitted file(s) in {wt.path} would NOT be included in "
            f"the merge.\n\nCommit them, add them to .gitignore if they are build "
            f"output, or pass --allow-dirty to merge without them.",
            id=item,
            dirty=list(dirty),
            path=str(wt.path),
        )
    empty = None if allow_empty else _lands_nothing(repo, it, wt)
    if empty is not None:
        return empty
    wrong = _wrong_base(st, it, wt, f"{cfg.flow.remote}/{wt.base}", item)
    # `is not None`, never truthiness: a refused Outcome is falsy (`Outcome.__bool__` is `ok`), so
    # `wrong or ...` dropped the wrong-base refusal and the merge landed (Bae26845463, L7d2051a7f6)
    return wrong if wrong is not None else _stale_pin_refusal(repo, cfg, wt, item)


#: Paths whose change cannot change what a pin check finds: the event log's own commits.
_LOG_ONLY = (".ddflow/events/", ".ddflow/blobs/")


def _still_the_target(repo: Path, seen: str, tip: str) -> bool:
    """Whether commit ``tip`` is ``seen``, or is past it only by event-log commits."""
    if not (tip and seen):
        return False
    if W.rev(repo, seen) == tip:
        return True
    moved = W.git(repo, "diff", "--name-only", seen, tip)
    return moved.ok and all(f.startswith(_LOG_ONLY) for f in moved.out.splitlines())


def _unchanged_recipes(repo: Path, target: str, tree: Path, tcfg) -> set[str]:
    """The pins the merged tree defines exactly as the target COMMIT does.

    Not as the primary checkout does: that may hold uncommitted or other-branch edits."""
    mine = {r.name: r for r in load_recipes(tree, tcfg)}
    with merge_tree(repo, target, target) as (theirs, why):
        if theirs is None:
            raise RuntimeError(str(why))
        return {r.name for r in load_recipes(theirs, Config.load(theirs)) if mine.get(r.name) == r}


def _not_the_owners(
    repo: Path, cfg, base: str, target: str, tree: Path, tcfg, stale: list[str]
) -> list[str]:
    """``stale`` less what the target's own live refresh owner lists: that drift is main's.

    Exempt by recipe, not by content: drift the branch ADDS to a pin that is already stale on
    the target, and whose recipe it leaves alone, is not detected (operator, Qf9036d04d6)."""
    held = PRM.read(repo, cfg) if stale else None
    if not (held and held.base == base and _still_the_target(repo, held.sha, target)):
        return stale
    listed = set(held.stale) & set(stale)
    theirs = listed & _unchanged_recipes(repo, target, tree, tcfg) if listed else set()
    return [n for n in stale if n not in theirs]


def _unverified_pins(wt: W.Worktree, item: str, why: str) -> O.Outcome:
    return O.refused(
        "worktree.merged",
        f"could not verify the pins of {wt.branch} merged with {wt.base}: {why}. Run `ddflow "
        "pins regenerate --check`, fix what stops it, and merge again; nothing was merged. "
        "([merge].stale_pins = warn lands it unverified.)",
        id=item,
    )


#: Recipes one refusal writes the command out for; the rest are named.
_PIN_COMMANDS = 8
#: What `pins regenerate` does for an agent. `--approval request` would ask a person past any rule.
_PIN_ANSWER = "for an agent a standing rule answers, or the command files a request"


def _pin_commands(names: list[str]) -> str:
    """The commands that re-record the recipes ``names``: one each, as a standing rule answers for
    one recipe at a time."""
    runs = [f"`ddflow pins regenerate --only {shlex.quote(n)}`" for n in names[:_PIN_COMMANDS]]
    more = ", ".join(map(shlex.quote, names[_PIN_COMMANDS:]))
    return " and ".join(runs) + (f" (and the same for {more})" if more else "")


def _stale_pin_refusal(repo: Path, cfg, wt: W.Worktree, item: str) -> O.Outcome | None:
    """`[merge].stale_pins = refuse` (Bb24dd5d331): the tree this landing makes carries a stale pin.

    A read-only, bounded `pins regenerate --check` in a scratch tree of the committed branch head
    with the base merged in (what ci checks), with that tree's own config, so recipes the branch
    moved are the ones checked. A pin stale on main with a live refresh owner of the very commit
    merged here, whose recipe the branch did not change, is main's, not this item's (extra drift
    the branch adds to such a pin is not detected). A check that cannot finish, or a tree that
    cannot be made, refuses (B82fbdb8881); a conflict is left to the landing, which fails on it."""
    if cfg.merge.stale_pins != "refuse" or not wt.path.is_dir():
        return None
    try:
        target = W.rev(repo, wt.base)  # the one commit both merged and compared with the owner's
        with merge_tree(
            repo,
            W.rev(repo, wt.branch) or W.head_sha(wt.path),
            target or wt.base,
            lambda: pin_files(repo, cfg),
        ) as (
            tree,
            why,
        ):
            if tree is None:
                lost = why.kind == CANNOT_MERGE
                return _unverified_pins(wt, item, str(why)) if lost else None
            tcfg = Config.load(tree)
            rep = regenerate_pins(tree, tcfg, check=True, bounded=True)
            unchecked = rep.problem or "; ".join(
                f"{p.name}: {p.unavailable}" for p in rep.unavailable
            )
            stale = [p.name for p in rep.stale]
            names = _not_the_owners(repo, cfg, wt.base, target, tree, tcfg, stale)
    except (OSError, ValueError, RuntimeError) as e:
        return _unverified_pins(wt, item, str(e) or type(e).__name__)
    if not names:
        return _unverified_pins(wt, item, unchecked) if unchecked else None
    return O.refused(
        "worktree.merged",
        f"pins STALE in {wt.branch} merged with {wt.base}: {', '.join(names)}. Re-record them "
        f"with {_pin_commands(names)} ({_PIN_ANSWER}; merge the base into the branch first when the "
        "drift is the base's), commit, and merge again; nothing was "
        "merged. ([merge].stale_pins = warn lands it and only says so.)",
        id=item,
        stale_pins=names,
    )


def _record_landing(
    log,
    item: str,
    wt,
    gates,
    *,
    borrowed: bool,
    outside,
    sha: str,
    branch_head: str,
    landed_before: str,
    landed_after: str,
) -> None:
    """Record `worktree.merged`: what the base points at now, and each gate's state at landing."""
    log.append(
        "worktree.merged",
        item,
        {
            "sha": sha,
            "branch_head": branch_head,
            "branch": wt.branch,
            # The target's range this merge added -- what a cherry-pick port re-applies.
            "landed_before": landed_before,
            "landed_after": landed_after,
            # Each gate's real state when it landed (Bb55340e14b), not the post-merge check's.
            "gates": gates.states,
            # Landed from a branch the item does not own (claimed --no-worktree).
            **({"borrowed": True, **_scope_fields(outside, listed=True)} if borrowed else {}),
        },
    )


def _failed_landing_outcome(
    repo: Path, cfg, log, it, wt, item: str, landed_note: str, r, *, borrowed: bool
) -> O.Outcome | None:
    """The outcome when git did not land and no note says it did; None when it landed.

    A merge that was tried and failed is a merge-gate outcome: the log-derived
    `merge_failure_rate` flow signal counts it, and without this it saw successes only.
    """
    if r.ok or landed_note:
        return None
    if r.attempted:  # a refused precondition says nothing about this branch
        GM.record_merge(
            log,
            cfg,
            repo,
            it,
            "failed",
            gates=G.load_gates(repo, cfg),
            tree=None if borrowed else wt.path,
            reason=(r.err or r.out or "merge failed")[:500],
            evidence={"branch": wt.branch, "git_exit": r.code},
        )
    return O.Outcome(
        kind="worktree.merged",
        data={"id": item, "sha": "", "dirty": []},
        exit=O.REFUSED if r.code == W.GIT_REFUSED else O.FAIL,
        reason=(r.err or r.out) + PD.dirt_hint(repo, cfg, r.err or r.out, repo),
    )


def _lands_nothing(repo: Path, it, wt: W.Worktree) -> O.Outcome | None:
    """A refusal when ``wt.branch`` has no commits its target lacks; else None.

    Landing it would record the item merged while nothing reached the target -- which
    is what an item bound to the WRONG tree did: its bound branch was empty, the work
    sat on another branch, and `merge` exited 0 (Bec8d5228c9, D-sticky-binding-remedy).
    Not refused when git cannot answer (`W.is_merged` is then False): that is for
    `W.merge` to report. ``wt.branch`` is the branch that would land: an item with a tree
    of its own refuses `--branch` earlier (`_what_to_land`), and a borrowed branch IS
    the one named, already asked the same question by `_branch_to_land`.
    """
    if not W.is_merged(repo, wt.branch, wt.base):
        return None
    return O.refused(
        "worktree.merged",
        f"{wt.branch!r} has no commits ahead of {wt.base!r}: merging it would land "
        f"nothing and record {it.id} merged. If {it.id}'s work is on another tree, bind "
        f"the item to it -- `ddflow update {it.id} --worktree <path>` -- and merge again; "
        f"if there is truly nothing to land, pass --allow-empty.",
        id=it.id,
        sha="",
        dirty=[],
        branch=wt.branch,
    )


def _dispose_tree(
    repo: Path, cfg, log, it, wt: W.Worktree, *, borrowed: bool, keep: bool, callers
) -> tuple[bool, str]:
    """(removed, why it was kept) for a landed item's tree.

    NEVER remove an ADOPTED tree (another harness created it; ddflow only adopted it). Nor
    a borrowed one: it is the caller's, or whoever's has that branch checked out. Nor the
    one the caller stands in: its shell would be left in a deleted directory (B1172da8c35).
    """
    if borrowed:
        return False, f"no worktree of its own: {wt.branch!r} was landed, no tree touched."
    if it.adopted:
        return False, f"worktree {wt.path} kept: adopted, not created by ddflow."
    if not cfg.worktree.remove_on_merge or keep:
        return False, ""
    if stands_in(wt.path, *callers):
        return False, (
            f"worktree {wt.path} kept: you are standing in it, and removing it would leave "
            f"your shell in a deleted directory. Leave it now: cd {shlex.quote(str(W.repo_root(repo)))} -- once "
            f"{it.id} is complete, `ddflow cleanup --apply` removes the tree, also when another "
            "agent runs it while you are still here."
        )
    gone = dispose_tree(repo, cfg, log, wt, item=it)
    return (True, "") if gone.removed else (False, gone.why)


def _scope_fields(outside: list[str] | None, *, listed: bool) -> dict[str, Any]:
    """`outside_globs` as recorded and returned: a list always, and `outside_globs_unknown`
    beside it -- true when git could not list the landing's paths, false when it did, null
    when nothing was listed (``listed=False``: an item landing its own worktree, whose globs
    are its lease) -- so an empty list is never read as a clean scope that nobody checked
    (B4e42502034)."""
    if not listed:
        return {"outside_globs": [], "outside_globs_unknown": None}
    if outside is None:
        return {"outside_globs": [], "outside_globs_unknown": True}
    return {"outside_globs": outside, "outside_globs_unknown": False}


def _refreshed_and_head(repo: Path, cfg, wt, borrowed: bool):
    """The refreshed documents and the tip that lands: a borrowed branch's own tip, untouched."""
    if borrowed:
        return {}, W.rev(repo, wt.branch)
    return _refresh_documents(repo, cfg, wt), W.head_sha(wt.path)


def _stranded_or_refusal(repo, cfg, st, it, wt, dirty, item, allow_dirty, allow_empty):
    """``(stranded, refusal)``. B352f5d8f05: a branch already on the target with no merge
    outcome is a landing whose record died (a busy events lock); it is recorded by
    `_record_stranded`, not refused as "nothing ahead"."""
    clean = allow_dirty or not dirty  # a dirty tree is refused as for any landing
    if (
        clean
        and not allow_empty
        and cfg.flow.integration != "pr"
        and _landed_unrecorded(repo, it, wt)
    ):
        return True, None
    return False, _landing_refusal(repo, cfg, st, it, wt, dirty, item, allow_dirty, allow_empty)
