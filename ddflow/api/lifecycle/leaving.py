"""`pause` and `stop`: how an agent leaves, with its work saved and no item left RUNNING.

Nothing used to run when an agent stopped -- tokens out, a compaction, a person's stop -- so
its items stayed RUNNING under a lease that lapsed, and the next agent met a crash that was
never one (R63d0066ef7). `pause` is the one way to step away from an item and `stop` is
that for everything an agent holds, finishing what the gates already allow.

Three rules the code below keeps:

* **Nothing is discarded, and nothing is forced.** The WIP goes on the item's own branch
  through git's usual hooks. When the commit cannot or must not happen (a hook refuses it,
  the tree is mid-conflict or off its branch) the files stay in the tree, which is kept,
  and the caller is told: a pause that keeps the work beats a RUNNING item whose lease
  lapses. Conflict markers are never committed, because `git add` would call them resolved.
* **`stop` finishes only what is finished.** It lands an item whose every other gate has
  passed, and completes it only on a verdict with no blocker at all: a plain `complete`
  over `unavailable` or `partial` gates can be answered by a standing approval rule, and
  nobody may be watching when an agent leaves.
* **Nothing is pushed.** Everything here is local; a pull request flow parks the item as
  `merge` always does.

`stop --auto` is the call a harness hook makes with nobody there: it pauses what the agent
holds and lands nothing, so an unattended exit can never ship work. A contested item stays
as it is in both forms, named under `left`: `resolve` settles it, and a pause must not.

Part of `ddflow.api.lifecycle`, which re-exports the public names defined here."""

from __future__ import annotations

import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...adapters import git as G
from ...adapters.clock import DEFAULT as CLOCK
from ...core import outcome as O
from ...core.model import fold
from ...infra import worktree as W
from ...services import completion as CM
from ...services import leases as L
from ...services import orchestrator as ORCH
from ...services.lanes import owner as OW
from .._base import _load_fresh
from ._common import _require
from .author import _author_model
from .claim import _in_leased_tree, _tree_of
from .complete import complete
from .complete.checks import _umbrella_children
from .heartbeat import _commit_events, _inbox, _waiters
from .merge import merge

EVENT = "item.paused"
#: Why `stop --auto` paused an item: it reads nothing, so this is all it can say.
AUTO_NOTE = "paused unattended by `ddflow stop --auto`: read the branch and its gates"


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
    model: str
    agent: str
    auto: bool
    called_from: Path | None
    shell_cwd: Path | None
    on_progress: Callable[[str], None] | None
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
    repo: Path, log, cfg, it, note: str, keep: Callable[[], dict[str, Any] | None] | None = None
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
    lease = it.lease
    with log.transaction():
        if keep is not None and (row := keep()) is not None:
            return {"stopped": row}
        log.append(
            EVENT,
            it.id,
            {
                "note": note,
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
    repo: Path, item: str, *, note: str, agent: str = "", called_from: Path | None = None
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
        repo, log, cfg, it, note.strip(), lambda: _taken_meanwhile(repo, agent, item, here)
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


def _wears(log, cfg, lease=None) -> str:
    """Why the caller only WEARS its name, "" when the name is its own (Bb065a37591).

    A caller that named nobody resolves to the tree-derived default, which every process in
    that tree shares: the holder that claimed with no `--agent`, and a reviewer agent run there
    afterwards. The control session that made the claim tells them apart (`lane.owned`). A
    caller that says who it is (`--agent`, `DDFLOW_AGENT`, a declaration, config) is not asked:
    a lane resumed in a new session under its own name is still itself.

    Ports: the owner records come from the event log this command holds, and the caller's
    control session from `owner.current_instance` (the process tree and the harness session
    files through `infra.procowner`, the environment through the Env port, the session
    variables from the harness descriptors). Nothing here reads the environment itself."""
    if cfg.sources.get("agent.id", "default") != "derived":
        return ""
    since = float(lease.acquired_at) if lease is not None else 0.0
    return OW.not_the_claimer(
        log.read_all(), cfg, log.agent_id, OW.current_instance(cfg), since=since
    )


def _acts_as(log, cfg, lease=None) -> str:
    """Whose leases the caller may leave: its own identity's, or nobody's while it only wears
    the name of a claim another control session made."""
    return "" if _wears(log, cfg, lease) else log.agent_id


def _not_its_session(log, cfg, item: str = "", lease=None) -> str:
    """What to tell a caller that wears a holder's name from another control session, "" for
    any other caller. Names the two ways on: say who you are, or claim from this session."""
    why = _wears(log, cfg, lease)
    if not why:
        return ""
    again = f"`ddflow claim {item}`" if item else "`ddflow claim <item>`"
    return (
        f"{log.agent_id} is this tree's default name, and {why}: a live claim is left "
        f"only by the session that made it. A reviewer or tool run in the tree has nothing to "
        f"stop. If the work is yours from a new session, {again} again here (this session "
        f"becomes the owner), or name yourself with --agent."
    )


def _nothing_held(log, cfg, st) -> str:
    """Why `stop` has nothing to leave: the caller holds nothing, or only wears the name of
    live claims another control session made (which it then names)."""
    worn = sorted(
        iid
        for iid, it in st.items.items()
        if it.lease and it.lease.holder == log.agent_id and not it.removed and not it.terminal
    )
    why = _not_its_session(log, cfg, worn[0], st.items[worn[0]].lease) if worn else ""
    return f"{log.agent_id} holds nothing" + (f": {why}" if why else "")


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


def _not_done(repo: Path, log, cfg, st, it, model: str) -> str:
    """Why ``it`` is not finished work, "" when landing and completing it needs no one."""
    if it.kind == "phase" or _umbrella_children(st, it):
        return f"a {it.kind} with work beneath it is closed by `ddflow complete {it.id}`"
    wt = _tree(repo, it)
    changes = _changes(wt) if wt else []
    if changes is None:
        return f"git could not read {wt.path}"
    if changes:
        return "the tree holds uncommitted work"
    author, _source = _author_model(st, log.agent_id, model, cfg)
    landing = wt is not None and not it.merged_sha
    v = CM.verdict(st, cfg, it.id, repo=repo, model=author, landing=landing)
    return v.blockers[0] if v.blockers else ""


def _lost_row(
    repo: Path, ctx: Leaving, log, cfg, it, *, landed: bool = False
) -> dict[str, Any] | None:
    """The row of an item that is no longer ours, None while it is ours to act on: asked from
    a fresh fold right before each act, because judging gates and landing the item before
    this one take minutes and a lease that lapsed meanwhile is someone else's. No lease also
    means lost, as someone gave it back for us, unless ``landed``: then it was our own landing.
    No lock spans the act: what is left is a claim landing between this and the event, and
    an act already under way, which nothing can undo (the release in `_record` names the paused claim, so it still spares that one)."""
    if (landed and it.lease is None) or _mine(
        repo, cfg, it, log, _tree_of(ctx.called_from or repo)
    ):
        return None
    holder = it.lease.holder if it.lease else "nobody"
    return {"item": it.id, "did": "lost", "why": f"no longer held here: now {holder}'s"}


def _paused_row(
    repo: Path, ctx: Leaving, item: str, why: str, *, landed: bool = False
) -> dict[str, Any]:
    """Pause ``item`` on the way out; `why` it was not finished goes in the note.

    With a guard (an automatic stop), the guard's fresh fold and the pause's append share ONE
    hold of the log's append lock (`_record`): a sibling session cannot start between the check
    and the write (Be404de308f); one that tries waits, then finds the item paused."""
    log, cfg, st = _load_fresh(repo, ctx.agent)
    if (lost := _lost_row(repo, ctx, log, cfg, st.items[item], landed=landed)) is not None:
        return lost
    note = " -- ".join(filter(None, [ctx.note, why]))

    def keep() -> dict[str, Any] | None:
        # Asked under the append lock, on a fold read there: the item still ours (a peer that
        # claimed or landed it meanwhile wins), and the caller's guard (Be404de308f).
        flog, fcfg, fst = _load_fresh(repo, ctx.agent)
        if (gone := _lost_row(repo, ctx, flog, fcfg, fst.items[item], landed=landed)) is not None:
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
        "committed": done["committed_count"],
        "not_committed": done["not_committed"],
        "continuation": done["continuation"],
    }


def _lost_now(repo: Path, ctx: Leaving, item: str, *, landed: bool = False) -> dict | None:
    """`_lost_row` from a fresh fold: the question before every act."""
    log, cfg, st = _load_fresh(repo, ctx.agent)
    return _lost_row(repo, ctx, log, cfg, st.items[item], landed=landed)


def _land(repo: Path, ctx: Leaving, item: str, where: dict) -> tuple[bool, dict | None]:
    """(this landing gave the lease back, the row when that is as far as this item goes)."""
    merged = merge(
        repo, item, model=ctx.model, agent=ctx.agent, on_progress=ctx.on_progress, **where
    )
    if merged.exit != O.OK:
        return False, _paused_row(repo, ctx, item, f"merge refused: {merged.reason}")
    if merged.data.get("pr"):  # a person lands it; `pr sync` completes it
        return False, {"item": item, "did": "parked", "why": f"in review: {merged.data['pr']}"}
    return bool(merged.data.get("lease_released")), None


def _leave(repo: Path, ctx: Leaving, item: str) -> dict[str, Any]:
    """Finish ``item`` if the gates allow, else pause it; the row says which."""
    if (lost := _lost_now(repo, ctx, item)) is not None:
        return lost
    log, cfg, st = _load_fresh(repo, ctx.agent)
    it = st.items[item]
    if (contested := L.contest_refusal(it, EVENT, "paused")) is not None:
        return {"item": item, "did": "left", "why": contested.reason}
    why = AUTO_NOTE if ctx.auto else _not_done(repo, log, cfg, st, it, ctx.model)
    if why:
        return _paused_row(repo, ctx, item, why)
    if (lost := _lost_now(repo, ctx, item)) is not None:
        return lost
    where = {"called_from": ctx.called_from, "shell_cwd": ctx.shell_cwd}
    landed = False  # a lease given back by THIS call's merge: the one excuse (`_lost_row`)
    if it.worktree and not it.merged_sha:
        landed, row = _land(repo, ctx, item, where)
        if row is not None:
            return row
    log, cfg, st = _load_fresh(repo, ctx.agent)
    why = _not_done(repo, log, cfg, st, st.items[item], ctx.model)
    if why:
        return _paused_row(repo, ctx, item, why, landed=landed)
    if (lost := _lost_now(repo, ctx, item, landed=landed)) is not None:
        return lost
    done = complete(repo, item, model=ctx.model, agent=ctx.agent, **where)
    if done.exit != O.OK:
        return _paused_row(repo, ctx, item, f"complete refused: {done.reason}", landed=landed)
    return {"item": item, "did": "completed", "why": ""}


def stop(
    repo: Path,
    *,
    note: str = "",
    model: str = "",
    agent: str = "",
    auto: bool = False,
    called_from: Path | None = None,
    shell_cwd: Path | None = None,
    on_progress: Callable[[str], None] | None = None,
    guard: Callable[[Any], str] | None = None,
) -> O.Outcome:
    """Leave: everything held is finished (gates allowing) or paused. Pushes nothing.
    ``guard`` (automatic stops) is asked of a fresh fold before each pause; what it answers
    keeps that item held (`kept`)."""
    log, cfg, st = _load_fresh(repo, agent)
    held = _held(repo, cfg, st, log, _tree_of(called_from or repo))
    if not held:
        return O.nothing(
            "stop",
            _nothing_held(log, cfg, st),
            actions=[],
            completed=[],
            parked=[],
            paused=[],
            left=[],
            lost=[],
            kept=[],
        )
    ctx = Leaving(note.strip(), model, agent, auto, called_from, shell_cwd, on_progress, guard)
    rows = [_leave(repo, ctx, item) for item in held]

    def did(what: str) -> list[str]:
        return [r["item"] for r in rows if r["did"] == what]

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
