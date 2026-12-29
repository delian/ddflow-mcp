"""`pause` and `stop`: how an agent leaves, with its work saved and no item left RUNNING.

Nothing used to run when an agent stopped -- tokens out, a compaction, a person's stop -- so
its items stayed RUNNING under a lease that lapsed, and the next agent met a crash that was
never one (R63d0066ef7). `pause` is the one way to step away from an item and `stop` is
that for everything an agent holds.

Three rules the code below keeps:

* **Nothing is discarded, and nothing is forced.** The WIP goes on the item's own branch
  through git's usual hooks. When the commit cannot or must not happen (a hook refuses it,
  the tree is mid-conflict or off its branch) the files stay in the tree, which is kept,
  and the caller is told: a pause that keeps the work beats a RUNNING item whose lease
  lapses. Conflict markers are never committed, because `git add` would call them resolved.
* **`stop` lands nothing.** It used to merge and complete what the gates allowed, and so
  landed an item its lane had parked on two pending approvals with two reviewer gates
  passed on older trees (B1af15cdf54; operator Qaf8ca303aa, Q300e1cbabd). Stop means pause:
  each row names what the item owes, and landing is an explicit act of the agent's.
* **Nothing is pushed.** Everything here is local.

`stop --auto` is the call a harness hook makes with nobody there; it differs only in its
note and its guard. A contested item stays as it is in both forms, named under `left`:
`resolve` settles it, and a pause must not.

Part of `ddflow.api.lifecycle`, which re-exports the public names defined here."""

from __future__ import annotations

import shlex
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from ...adapters import git as G
from ...adapters.clock import DEFAULT as CLOCK
from ...core import outcome as O
from ...core.model import fold
from ...infra import worktree as W
from ...services import gates as GD
from ...services import leases as L
from ...services import orchestrator as ORCH
from ...services import pause_note as HO
from ...services.completion import changed_paths
from ...services.lanes import exit_report as XR
from ...services.logview import transaction_state
from .._base import _load_fresh
from ..report import keep_report
from ._common import _require
from .claim import _in_leased_tree, _tree_of
from .heartbeat import _commit_events, _inbox, _waiters
from .leaving_session import _acts_as, _not_its_session, _nothing_held, _wears

EVENT = "item.paused"
#: Why `stop --auto` paused an item: it reads nothing, so this is all it can say.
AUTO_NOTE = "paused unattended by `ddflow stop --auto`: read the branch and its gates"
#: Why a plain `stop` paused an item (B1af15cdf54). It names no landing recipe: that differs
#: by item (a phase, a pull-request flow, work already merged); the row's `owed` and
#: `continuation` and `gate status` say what this one needs.
LANDS_NOTHING = (
    "stop pauses and lands nothing: resume with `ddflow claim {item}`; "
    "`ddflow gate status {item}` shows what it owes and the next call"
)


@dataclass(frozen=True)
class Saved:
    """What `_save` did with an item's tree."""

    head: str = ""
    committed: tuple[str, ...] = ()
    left: tuple[str, ...] = ()
    #: Why ``left`` was not committed; "" when nothing was left.
    why: str = ""


@dataclass(frozen=True)
class Leaving:
    """What `stop` passes down for each item: who is leaving and from where."""

    note: str
    agent: str
    auto: bool
    called_from: Path | None
    #: Asked of a FRESH fold just before each automatic pause: a non-empty answer keeps the item
    #: held and is the row's why (Be404de308f: a sibling session that started after the caller's
    #: own check must not have its item paused under it).
    guard: Callable[[Any], str] | None = None


def _tree(repo: Path, it) -> W.Worktree | None:
    """The item's tree when it is still on disk, else None."""
    if not it.worktree:
        return None
    path = W.load_path(repo, it.worktree)
    if not path.is_dir():
        return None
    return W.Worktree(item=it.id, path=path, branch=it.branch, base=it.base)


def _changes(wt: W.Worktree) -> list[G.StatusEntry] | None:
    """The tree's uncommitted work, caches left out; None when git could not read it."""
    entries = G.parse_status(G.status_run(wt.path, untracked="all"))
    return None if entries is None else [e for e in entries if not W.is_cache(e.path)]


def _not_committable(wt: W.Worktree, entries: list[G.StatusEntry]) -> str:
    """Why a commit here would be wrong, "" when it would not."""
    if any(e.unmerged for e in entries):
        return "the tree has unresolved conflicts: committing would land the markers"
    on = W.git(wt.path, "branch", "--show-current").out.strip()
    if on != wt.branch:
        return f"the tree is on {on or 'a detached HEAD'}, not on {wt.branch}"
    return ""


def _save(repo: Path, cfg, it) -> Saved:
    """Commit the item's uncommitted work on its branch, or say why it stays in the tree."""
    wt = _tree(repo, it)
    if wt is None:
        return Saved()
    head = W.head_sha(wt.path)
    entries = _changes(wt)
    if entries is None:
        return Saved(head=head, why=f"git could not read {wt.path}")
    paths = [p for e in entries for p in e.paths]
    if not paths:
        return Saved(head=head)
    why = _not_committable(wt, entries)
    if why:
        return Saved(head=head, left=tuple(paths), why=why)
    made = W.commit(wt, cfg.lease.pause_commit_message.replace("{item}", it.id), paths)
    if not made.ok:
        said = (made.err or made.out).strip().splitlines() or [f"exit {made.code}"]
        return Saved(head=head, left=tuple(paths), why=f"git refused the commit: {said[0]}")
    return Saved(head=W.head_sha(wt.path), committed=tuple(paths))


def _record(
    repo: Path,
    log,
    cfg,
    it,
    note: str,
    keep: Callable[[], dict[str, Any] | None] | None = None,
    next_step: str = "",
) -> dict[str, Any]:
    """Save the work, record the pause and give the lease back: the item is OPEN after this.

    The pause comes before the release, so a crash between them leaves a held item a retry
    finishes, never a note-less OPEN one. ``keep`` (an automatic stop's guard) is asked under
    the log's append lock, right before the pause is written, and only the two appends share
    that hold: the git save before and the remote settle and fold after stay outside it
    (Be404de308f). A row from it (the item was lost meanwhile, or the guard keeps it) writes
    nothing and comes back as ``{"stopped": row}``."""
    saved = _save(repo, cfg, it)
    waiting = _waiters(repo, it.id)  # before the release: see `release`
    state = fold(log.read_all(), strict=False)
    change = {"defs": GD.load_gates(repo, cfg), "diff": partial(changed_paths, repo, it)}
    owing = HO.owed(state, cfg, it.id, CLOCK.wall(), repo=repo, **change)
    step = next_step.strip() or HO.default_next(it.id, owing)
    lease = it.lease
    with transaction_state(log):
        if keep is not None and (row := keep()) is not None:
            return {"stopped": row}
        log.append(
            EVENT,
            it.id,
            {
                "note": note,
                "next": step,
                "owed": owing,
                "holder": lease.holder if lease else log.agent_id,
                "sha": saved.head,
                "branch": it.branch,
                "worktree": it.worktree,
                "committed": len(saved.committed),
                "uncommitted": len(saved.left),
                "not_committed": saved.why,
            },
        )
        if lease is not None:
            L.release_claim(log, it.id, holder=lease.holder, event=lease.event, note="paused")
    if lease is not None:
        L.settle_remote(log, cfg, it.id, dropped=[lease.holder])
    result = {
        "id": it.id,
        "paused": True,
        "sha": saved.head,
        "branch": it.branch,
        "worktree": it.worktree,
        # The names are capped, the counts are not: a cap must never read as "fewer".
        "committed": list(saved.committed[: cfg.lease.pause_listed_files]),
        "uncommitted": list(saved.left[: cfg.lease.pause_listed_files]),
        "committed_count": len(saved.committed),
        "uncommitted_count": len(saved.left),
        "not_committed": saved.why,
        "next": step,
        "owed": owing,
        "woke": waiting,
    }
    events = log.read_all()
    current = fold(events, strict=False)
    now = CLOCK.wall()
    remaining = ORCH.remaining_resume_attempts(events, cfg, now)
    current_item = current.items.get(it.id, it)
    continuation = ORCH.continuation_row(
        cfg,
        current,
        current_item,
        note=note,
        owner=log.agent_id,
        now=now,
        remaining=remaining.get(it.id),
        repo=str(repo),
    )
    lease = current_item.lease
    peer = lease and lease.live(now, cfg.lease.grace_s) and lease.holder != log.agent_id
    if continuation["verb"] != "question" and (
        peer or current_item.terminal or current_item.removed
    ):
        holder = lease.holder if peer else "operator"
        state = "already_claimed" if peer else "terminal"
        detail = f"owned by live peer {holder}" if peer else "terminal or removed in the fresh fold"
        continuation = {
            "schema": "dispatch_action@1",
            "id": f"owned:{it.id}",
            "kind": "ownership",
            "state": state,
            "verb": "none",
            "item": it.id,
            "owner": holder,
            "blocker": {"kind": "peer_lease" if peer else "terminal", "detail": detail},
            "deadline_at": int(now + cfg.lease.ttl_s),
            "attempt_budget": 0,
            "next_call": {
                "cli": ORCH._cli_in_repo(
                    f"ddflow show {shlex.quote(it.id)}", str(repo), owner=log.agent_id
                ),
                "mcp": {
                    "tool": "ddflow_show",
                    "arguments": {"id": it.id, "as_agent": log.agent_id},
                },
            },
        }
    result["continuation"] = continuation
    return result


def pause(
    repo: Path,
    item: str,
    *,
    note: str,
    agent: str = "",
    called_from: Path | None = None,
    next_step: str = "",
) -> O.Outcome:
    """Step away from an item you hold: WIP committed, note recorded, lease released."""
    empty = {
        "id": item,
        "paused": False,
        "committed": [],
        "uncommitted": [],
        "committed_count": 0,
        "uncommitted_count": 0,
    }
    if not note.strip():
        return O.refused(
            EVENT,
            f"`pause {item}` needs --note '<where I stopped, next step>': the note is what "
            f"the next agent starts from. Nothing was changed.",
            **empty,
        )
    log, cfg, st = _load_fresh(repo, agent)
    it = _require(st, item, EVENT, cfg.lease.grace_s, log.clone_id(create=False))
    if isinstance(it, O.Outcome):
        return it
    lease = it.lease
    if lease is None:
        return O.nothing(EVENT, f"no lease on {item}: nothing to pause", **empty)
    if (contested := L.contest_refusal(it, EVENT, "paused")) is not None:
        return contested
    refusal, _forced = L.foreign_guard(log, cfg, item, force=False, reason="", what="pausing it")
    if refusal:
        return O.refused(EVENT, refusal, **empty)
    here = _tree_of(called_from or repo)
    if lease.holder != _acts_as(log, cfg, lease) and not _tree_speaks(repo, cfg, lease, here):
        return O.refused(
            EVENT,
            (_not_its_session(log, cfg, item, lease) if lease.holder == log.agent_id else "")
            or f"{item} is held by {lease.holder}, not by {log.agent_id}: a pause is its "
            f"holder's. Ask them, or inspect the tree and `ddflow release {item}`.",
            **empty,
        )
    done = _record(
        repo,
        log,
        cfg,
        it,
        note.strip(),
        lambda: _taken_meanwhile(repo, agent, item, here),
        next_step,
    )
    if (lost := done.get("stopped")) is not None:
        return O.refused(EVENT, lost["why"], **empty)
    return O.ok(
        EVENT,
        **done,
        **_inbox(repo, cfg, cfg.agent.id or log.agent_id, consume=False),
        **_commit_events(log, cfg, f"pause {item}", "release"),
    )


def _taken_meanwhile(repo: Path, agent: str, item: str, here: Path | None) -> dict[str, Any] | None:
    """Asked under the append lock, on a fold read there, right before a pause is written
    (Bd7bb244b65): does the caller still own the claim it was allowed to pause a moment ago?
    Only the case the first look cannot settle is decided here: the claim is under the
    caller's NAME, and the control session that holds it is by now another one (the holder's
    own session claimed again meanwhile). Then the pause writes nothing. A claim another LANE
    took meanwhile is left to `_record`, whose release names the paused claim and spares the
    new one, as before."""
    log, cfg, st = _load_fresh(repo, agent)
    it = st.items.get(item)
    lease = it.lease if it is not None else None
    if lease is None or lease.holder != log.agent_id or _tree_speaks(repo, cfg, lease, here):
        return None
    why = _not_its_session(log, cfg, item, lease)
    return {"item": item, "did": "lost", "why": why} if why else None


def _now() -> float:
    return CLOCK.wall()


def _tree_speaks(repo: Path, cfg, lease, here: Path | None) -> bool:
    """May a caller under ANOTHER identity act for this lease because it stands in the
    lease's tree? Only once the lease is no longer live (B900f0b671b): the exception is for a
    holder that vanished and left its item RUNNING (R63d0066ef7). A live claim belongs to its
    holder: a reviewer agent, hook or stray shell in that tree must never pause or release it
    (a roborev review's `ddflow stop` did exactly that, twice)."""
    return not lease.live(_now(), cfg.lease.grace_s) and _in_leased_tree(repo, lease.worktree, here)


def _mine(repo: Path, cfg, it, log, here: Path | None) -> bool:
    """Does the caller hold ``it`` (its name, and for a tree-default name its control session:
    `_wears`), or is this the tree of a LAPSED claim (`_tree_speaks`)?"""
    return bool(
        it.lease
        and not it.removed
        and not it.terminal
        and (
            # the name first: only a lease under the caller's own name is asked for its session
            (it.lease.holder == log.agent_id and not _wears(log, cfg, it.lease))
            or _tree_speaks(repo, cfg, it.lease, here)
        )
    )


def _held(repo: Path, cfg, st, log, here: Path | None) -> list[str]:
    """The items the caller holds."""
    return sorted(iid for iid, it in st.items.items() if _mine(repo, cfg, it, log, here))


def _lost_row(repo: Path, ctx: Leaving, log, cfg, it) -> dict[str, Any] | None:
    """The row of an item that is no longer ours, None while it is ours to act on: asked from
    a fresh fold right before each act, because saving the items before this one takes time
    and a lease that lapsed meanwhile is someone else's. No lease also means lost: someone
    gave it back for us. No lock spans the act: what is left is a claim landing between this
    and the event (the release in `_record` names the paused claim, so it spares that one)."""
    if _mine(repo, cfg, it, log, _tree_of(ctx.called_from or repo)):
        return None
    holder = it.lease.holder if it.lease else "nobody"
    return {"item": it.id, "did": "lost", "why": f"no longer held here: now {holder}'s"}


def _paused_row(repo: Path, ctx: Leaving, item: str, why: str) -> dict[str, Any]:
    """Pause ``item`` on the way out; `why` it was not finished goes in the note.

    With a guard (an automatic stop), the guard's fresh fold and the pause's append share ONE
    hold of the log's append lock (`_record`): a sibling session cannot start between the check
    and the write (Be404de308f); one that tries waits, then finds the item paused."""
    log, cfg, st = _load_fresh(repo, ctx.agent)
    if (lost := _lost_row(repo, ctx, log, cfg, st.items[item])) is not None:
        return lost
    note = " -- ".join(filter(None, [ctx.note, why]))

    def keep() -> dict[str, Any] | None:
        # Asked under the append lock, on a fold read there: the item still ours (a peer that
        # claimed or landed it meanwhile wins), and the caller's guard (Be404de308f).
        flog, fcfg, fst = _load_fresh(repo, ctx.agent)
        if (gone := _lost_row(repo, ctx, flog, fcfg, fst.items[item])) is not None:
            return gone
        if ctx.guard is not None and (why_keep := ctx.guard(fst)):
            return {"item": item, "did": "kept", "why": why_keep}
        return None

    done = _record(repo, log, cfg, st.items[item], note, keep)
    if "stopped" in done:
        return done["stopped"]
    return {
        "item": item,
        "did": "paused",
        "why": why,
        "owed": done["owed"],
        "committed": done["committed_count"],
        "not_committed": done["not_committed"],
        "continuation": done["continuation"],
    }


def _lost_now(repo: Path, ctx: Leaving, item: str) -> dict | None:
    """`_lost_row` from a fresh fold: the question before every act."""
    log, cfg, st = _load_fresh(repo, ctx.agent)
    return _lost_row(repo, ctx, log, cfg, st.items[item])


def _leave(repo: Path, ctx: Leaving, item: str) -> dict[str, Any]:
    """Pause ``item``; the row says why, what it owes (`owed`) and how to resume."""
    if (lost := _lost_now(repo, ctx, item)) is not None:
        return lost
    _log, _cfg, st = _load_fresh(repo, ctx.agent)
    if (contested := L.contest_refusal(st.items[item], EVENT, "paused")) is not None:
        return {"item": item, "did": "left", "why": contested.reason}
    return _paused_row(
        repo, ctx, item, AUTO_NOTE if ctx.auto else LANDS_NOTHING.format(item=shlex.quote(item))
    )


def _report_exit(log, rows: list[dict[str, Any]], *, auto: bool = False) -> None:
    """Write the lane's `lane.exit_reported`: its decision per item, what each still owes and
    its last step. A lane that died before it could stop gets a derived report instead."""
    events = log.read_all()  # one snapshot for both the state and the last step
    st = fold(events, strict=False)
    last = next(
        (e.kind for e in reversed(events) if e.agent == log.agent_id and e.kind != XR.EVENT), ""
    )
    items = []
    for r in rows:
        paused = st.items[r["item"]].paused if r["item"] in st.items else {}
        items.append(
            {
                "item": r["item"],
                "decision": r["did"],
                "why": r.get("why", ""),
                "owed": list(paused.get("owed") or []) if r["did"] == "paused" else [],
                **{k: str(r[k]) for k in ("backup", "merged_sha") if r.get(k)},
            }
        )
    data = {"lane": log.agent_id, "items": items, "last_step": last}
    log.append(XR.EVENT, log.agent_id, {**data, "auto": True} if auto else data)


def _leave_nothing(log, cfg, st, *, auto: bool = False) -> O.Outcome:
    """`stop` of a caller that holds nothing. An agent that only files records (a planner, a
    researcher) still has its own event log to commit; one that merely wears a holder's name has
    not."""
    why, somebody_else = _nothing_held(log, cfg, st)
    # A lane says it stopped, holding nothing too, or `lanes` offers it work forever.
    if not (auto or somebody_else) and any(
        e.agent == log.agent_id and e.kind.startswith(("session.", "lease."))
        for e in log.read_all()
    ):
        _report_exit(log, [])
    done = {} if somebody_else else _commit_events(log, cfg, "stop", "stop")
    if sha := done.get("events_committed"):
        why += f"; its event log committed as {sha[:10]}"
    if note := done.get("events_note"):
        why += f"; event log: {note}"
    empty: dict[str, list] = {
        k: [] for k in ("actions", "completed", "parked", "paused", "left", "lost", "kept")
    }
    return O.nothing("stop", why, **empty, **done)


def stop(
    repo: Path,
    *,
    note: str = "",
    agent: str = "",
    auto: bool = False,
    called_from: Path | None = None,
    guard: Callable[[Any], str] | None = None,
) -> O.Outcome:
    """Leave: everything held is paused, nothing is landed (B1af15cdf54). Pushes nothing.
    ``guard`` (automatic stops) is asked of a fresh fold before each pause; what it answers
    keeps that item held (`kept`)."""
    log, cfg, st = _load_fresh(repo, agent)
    held = _held(repo, cfg, st, log, _tree_of(called_from or repo))
    if not held:
        return _leave_nothing(log, cfg, st, auto=auto)
    ctx = Leaving(note.strip(), agent, auto, called_from, guard)
    rows = [_leave(repo, ctx, item) for item in held]

    def did(what: str) -> list[str]:
        return [r["item"] for r in rows if r["did"] == what]

    _report_exit(log, rows, auto=auto)
    for row in rows:  # a completion keeps its own
        if row["did"] in ("paused", "parked"):
            if said := keep_report(repo, row["item"], agent=agent):
                row["final_report"] = said
    body = {
        "actions": rows,
        "completed": did("completed"),
        "parked": did("parked"),
        "paused": did("paused"),
        "left": did("left"),
        "lost": did("lost"),
        "kept": did("kept"),
        **_commit_events(log, cfg, "stop", "stop"),
    }
    if body["left"]:
        return O.refused(
            "stop", f"still held, `ddflow resolve` first: {', '.join(body['left'])}", **body
        )
    return O.ok("stop", **body)
