"""The shared view of live leases every claim, renew and retarget asks for.

``_fold`` reads the log into a ``State`` outside the append lock; the clash predicates
decide which overlapping globs another lease really covers.
"""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterator
from pathlib import Path

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.clock import Clock
from ...config import Config
from ...core import clock
from ...core import globs as GL
from ...core.admission import conflicts, glob_conflict
from ...core.admission import glob_clashes as _glob_clashes
from ...core.clock import iso_at
from ...core.events import RECOVERY_RESUMED_KIND
from ...core.flow import branch_name, line_key
from ...core.handlers.recovery import attempts_of
from ...core.model import HANDLERS, Item, Lease, State, upcast
from ...infra import worktree as W
from ...infra.log import EventLog, bare_agent_id
from ...infra.log._lock import _HELD, _held_key
from .. import changes as CH
from .. import leases as _leases
from .. import probe as PR
from ..leaseclock import localize
from ..logview import log_view, view_events, view_state
from .model import LeaseError


def _clone_field(log: EventLog, holder: str) -> dict[str, str]:
    """The clone a claim is made from, for the event payload; nothing when it has none
    (an older reader ignores the field: D-compat additive). A claim under the bare
    derived id (from before the clone suffix) only READS the clone id, never creates it:
    the suffix's creation time is what marks that id's claims as pre-suffix.

    `bare_agent_id` runs git, so it is asked only when the clone has no id yet: a caller
    under the append lock has then only to ask here once before taking it."""
    if not log.clone_id(create=False) and holder != bare_agent_id(log.root):
        log.clone_id()
    return _clone_read(log)


def _clone_read(log: EventLog) -> dict[str, str]:
    """`_clone_field` as the clone stands now, creating nothing: no git."""
    clone = log.clone_id(create=False)
    return {"clone": clone} if clone else {}


def _prepare_clone(log: EventLog, holder: str) -> None:
    """Make the clone id a claim by ``holder`` will record, before its append lock is
    taken. A caller that already holds it (a rebind) asked `_clone_field` itself."""
    if not _HELD.get(_held_key(log.lock_path), 0):
        _clone_field(log, holder)


def _wall_now(clock: Clock | None = None) -> float:
    """Wall time from a supplied clock, or the shared default clock port."""
    return (CLOCK if clock is None else clock).wall()


#: A fold the caller made UNDER the append lock and has appended nothing since: `_fold` hands
#: it back instead of reading and folding the log again (`pinned_fold`).
_PINNED: contextvars.ContextVar[tuple[Path, State] | None] = contextvars.ContextVar(
    "ddflow_leases_pinned_fold", default=None
)


@contextlib.contextmanager
def pinned_fold(log: EventLog, state: State | None) -> Iterator[None]:
    """Inside the block ``_fold(log)`` answers ``state``: the caller folded ``log`` under the
    append lock and appends nothing until the block ends, so no other writer can have moved it.
    An `update` decided from one fold and then folded four times more
    (B-update-add-globs-slow). The pin names the log's root: a fold of any other project inside
    the block reads its own log. ``None`` pins nothing. Never keep a pin across an append: the
    next fold must see it."""
    token = _PINNED.set(None if state is None else (Path(log.root), state))
    try:
        yield
    finally:
        _PINNED.reset(token)


def _fold(log: EventLog, *, clock: Clock | None = None) -> State:
    """The state of the log as read now: the `decide` that `EventLog.decide_then_append`
    runs outside the append lock, and again under it if the log changed in between."""
    now = _wall_now() if clock is None else _wall_now(clock)
    pinned = _PINNED.get()
    if pinned is not None and pinned[0] == Path(log.root):
        return localize(pinned[1], log, now)  # the pinned fold, timed as of now
    return localize(view_state(log), log, now)


def record_resume(
    log: EventLog,
    item: str,
    lease_event: str,
    *,
    clock: Clock | None = None,
    fresh_expiry: bool = False,
) -> bool:
    """Record one actual safe resume/expiry attempt, at most once for this lease event.

    The read and the possible append share one optimistic decision. Existing legacy expiry
    history makes an already-expired attempt visible; it is not another attempt. A repeated
    caller, clone, or per-item recovery applies no event. An absent identity is an error.
    Fresh-expiry callers identify a lease.expired just written by their operation: they
    deduplicate explicit resumes, not that authorising expiry. Backfill keeps old deadlines.
    Returns True iff this invocation appended the new recovery.resumed record.
    """
    if not isinstance(lease_event, str) or not lease_event:
        raise ValueError("record_resume requires the exact nonempty lease.event")

    def decide() -> State:
        events = view_events(log)  # before the state: a catch-up puts leases back as folded
        st = _fold(log, clock=clock)
        st._legacy_recovery_attempt = any(
            event.kind == "lease.expired"
            and event.subject == item
            and (event.data.get("event") or event.id) == lease_event
            for event in events
        )
        return st

    with log_view(), log.decide_then_append(decide) as st:
        seen = attempts_of(st).get(item, {})
        if lease_event in seen or (st._legacy_recovery_attempt and not fresh_expiry):
            # Existing resume/legacy history is one attempt; never slide its grace deadline.
            return False
        log.append(
            RECOVERY_RESUMED_KIND,
            item,
            {"at": iso_at(_wall_now(clock)), "lease": lease_event},
        )
    return True


def record_expiry_attempt(
    log: EventLog,
    item: str,
    lease_event: str,
    *,
    clock: Clock | None = None,
    fresh_expiry: bool = False,
) -> bool:
    """Attribute a matching expiry, preserving legacy deadlines unless explicitly fresh."""
    with log_view():  # recovery calls this with the lock held: then only what was appended is read
        for event in reversed(view_events(log)):
            if (
                event.subject == item
                and event.kind == "lease.expired"
                and (event.data.get("event") or event.id) == lease_event
            ):
                # Only an explicitly new expiry may supplement the legacy history with its
                # one canonical resume marker; a retry keeps the original attempt's deadline.
                return record_resume(log, item, lease_event, clock=clock, fresh_expiry=fresh_expiry)
    raise ValueError(f"cannot attribute recovery {item} to the intended expiry event {lease_event}")


def _assert_scope(log: EventLog, state: State | None, mark, item_id: str = "") -> None:
    """Refuse a supplied state whose owner and ledger position are not both proven.

    Re-entry alone is not proof: the caller must ALSO carry the mark from the successful
    optimistic decision. A later foreign append changes that mark and re-decides normally.
    Own appends under that already-validated transaction advance the caller's mark locally.
    This check is a handful of stats, never another whole-event-log fold.
    """
    if state is None:
        return
    owned = bool(_HELD.get(_held_key(log.lock_path), 0))
    if not owned or mark is None or log.mark() != mark:
        raise LeaseError(
            "verified_state needs its owning transaction and matching ledger mark",
            item=item_id,
        )
    if getattr(state, "_deferred_remote_drops", None) is None:
        state._deferred_remote_drops = []


class _ProvenLog:
    """Maintain a validated state and matching mark through THIS path's own appends.

    Every public append -- including batches through other follow-up helpers -- is first
    scoped, then projected by the SAME core handlers a full fold uses. There is no new IO
    port: all other behaviour delegates to the original ``EventLog``. A foreign marker or
    an unprojected state change therefore cannot be laundered by assigning a newer mark.
    """

    __slots__ = ("_log", "_state")

    def __init__(self, log: EventLog, state: State) -> None:
        _assert_scope(log, state, getattr(state, "_recovery_log_mark", None))
        self._log = log
        self._state = state

    def __getattr__(self, name: str):
        return getattr(self._log, name)

    def _project(self, events) -> None:
        for event in events:
            current = upcast(event)
            HANDLERS[current.kind](self._state, current)
            self._state.event_count += 1
            self._state.last_lamport = max(self._state.last_lamport, event.lamport)
        self._state._recovery_log_mark = self._log.mark()

    def append(self, *args, **kwargs):
        _assert_scope(
            self._log,
            self._state,
            getattr(self._state, "_recovery_log_mark", None),
        )
        event = self._log.append(*args, **kwargs)
        self._project([event])
        return event

    def append_many(self, items):
        _assert_scope(
            self._log,
            self._state,
            getattr(self._state, "_recovery_log_mark", None),
        )
        events = self._log.append_many(items)
        self._project(events)
        return events


def glob_clashes(
    state: State, cfg: Config, it: Item, holder: str, globs: list[str], now: float
) -> list[tuple[str, Lease, tuple[str, str]]]:
    """Every OTHER live lease ``globs`` would overlap: [(item id, lease, pair), ...].

    `glob_clash` is the first of these; `claim` and `update --globs` name them all.
    """
    return [
        (c.item, c.lease, c.pair)
        for c in _glob_clashes(
            state,
            cfg,
            it,
            globs,
            holder,
            against="live",
            live=unfinished_leases(state, cfg, now),
        )
    ]


def held_for_text(lz: Lease, now: float | None, activity) -> str:
    """``"held for N"`` or ``"held for N, last write M ago"`` for one clashing lease, or ""
    when it cannot be said. ``held for`` needs only `now` (the hold time is the lease's own
    `acquired_at`); ``last write`` also needs `activity` to read the worktree's newest
    change, so it is omitted rather than guessed when no reader is given. The ages are
    fact, never policy. A holder whose files stopped changing is exactly the wait that
    blocks three other agents while it only waits on CI (DX-lease-release-early)."""
    if now is None:
        return ""
    note = f"held for {_age(now, lz)}"
    if activity is not None:
        wrote = activity(lz)
        if 0 < wrote <= now:
            note += f", last write {clock.fmt_age(now - wrote, 'min')} ago"
    return note


def clash_report(
    clashes: list[tuple[str, Lease, tuple[str, str]]],
    *,
    now: float | None = None,
    activity=None,
) -> tuple[str, list[str]]:
    """The clash list as (text, item ids): one `'mine' overlaps 'theirs' held by H on I`
    clause per clash, and every conflicting item id (a waiter must wait on each), so one
    refusal names them all instead of the first (B-glob-refusal-names-one-conflict).

    With `now` and `activity` (a ``lease -> epoch`` reader), the refusal also says how
    long the holder has held the lease and when it last wrote its files, so a blocked
    agent can see whether the holder is going to finish or only waits on CI
    (DX-lease-release-early)."""
    text = "; ".join(
        f"{p0!r} overlaps {p1!r} held by {lz.holder} on {oid}"
        + ((note := held_for_text(lz, now, activity)) and f" ({note})")
        for oid, lz, (p0, p1) in clashes
    )
    # One other item that overlaps on two globs yields two clashes; a waiter must wait on
    # that item once, not twice.
    return text, list(dict.fromkeys(oid for oid, _lz, _p in clashes))


def glob_clash(
    state: State, cfg: Config, it: Item, holder: str, globs: list[str], now: float
) -> tuple[str, Lease, tuple[str, str]] | None:
    """The first OTHER live lease ``globs`` would overlap: (item id, lease, pair), or None.

    One copy, asked by `claim` and by `update --globs` on a claimed item, so widening a
    claim cannot take paths that claiming them would have been refused.
    """
    clash = glob_conflict(
        state,
        cfg,
        it,
        globs,
        holder,
        against="live",
        live=unfinished_leases(state, cfg, now),
    )
    return (clash.item, clash.lease, clash.pair) if clash else None


def unfinished_leases(state: State, cfg: Config, now: float) -> dict[str, Lease]:
    """The live leases of items still in progress. A finished item holds nothing: its
    lease may be unreleased, but its files are free."""
    return {
        i: lz
        for i, lz in state.active_leases(now, cfg.lease.grace_s).items()
        if not (i in state.items and state.items[i].terminal)
    }


def _holder_ref(repo: Path, lz: Lease, other: Item | None, cfg: Config, take: float) -> str:
    """The holder's side of the probe: its branch when git can resolve it to a commit, the
    default branch when the branch is unborn (a fresh holder forks from there, like a fresh
    claimant), or "" for a name git could not answer (a timeout, a missing git) -- a no-answer
    must stay exclusive, never fall back to the default branch in its place."""
    name = lz.branch if lz.branch else (branch_name(other, cfg) if other else "")
    if not name:
        return ""
    _sha, why = PR.tip(repo, name, take)
    if not _sha:
        return W.default_branch(repo) if "not a commit of this repository" in why else ""
    return name


def optimistic_clashes(
    log: EventLog,
    cfg: Config,
    state: State,
    it: Item,
    holder: str,
    clashes: list[tuple[str, Lease, tuple[str, str]]],
) -> tuple[list[tuple[str, Lease, tuple[str, str]]], list[str]]:
    """Split clashing pairs into what stays exclusive and what a clean merge-tree probe
    shares optimistically (DX-lease-hunk-optimistic).

    Off (default) every clash stays exclusive (`D-lease-overlap-only-by-break`). On, a
    pair whose holder's branch merges cleanly into the claimant's branch is dropped as
    optimistic -- git auto-merges the two branches' disjoint hunks, and the merge rebases
    the second instead of waiting -- and its glob is returned for the claim to record. A
    conflict, an unknown holder branch, or a probe that could not run stays exclusive: a
    silent no-answer fails closed to the refusal, never to an optimistic grant.
    """
    if not cfg.locks.optimistic:
        return clashes, []
    # The claimant's side of the probe is its ACTUAL branch -- the changes it would merge
    # with the holder's (the task's "the two branches' changes") -- and the default branch
    # only while it has none yet: a fresh claim forks from there, so the holder need only
    # merge clean into it. An unborn branch name resolves to the default branch.
    take = cfg.locks.probe_timeout_s
    mine_ref = it.lease.branch if it.lease and it.lease.branch else branch_name(it, cfg)
    if not mine_ref:
        # No branch name at all: a fresh claim forks from the default branch, so the
        # holder need only merge clean into it.
        mine_ref = W.default_branch(log.root)
    else:
        _sha, _why = PR.tip(log.root, mine_ref, take)
        if not _sha and "not a commit of this repository" in _why:
            # Unborn: the branch names nothing yet -- a fresh claim forking from the
            # default branch -- so the holder need only merge clean into it there.
            mine_ref = W.default_branch(log.root)
    kept: list[tuple[str, Lease, tuple[str, str]]] = []
    optimistic: list[str] = []
    seen: dict[tuple[str, str], PR.Probe] = {}
    for other_id, lz, (mine, theirs) in clashes:
        other = state.items.get(other_id)
        holder_ref = _holder_ref(log.root, lz, other, cfg, take)
        if not holder_ref:
            # A holder branch git could not resolve to a commit (a timeout, a missing git) is
            # a no-answer against the holder's real tip: stay exclusive (see `mine_ref`).
            kept.append((other_id, lz, (mine, theirs)))
            continue
        probe = seen.get((mine_ref, holder_ref))
        if probe is None:
            probe = PR.run(
                log.root,
                mine_ref,
                holder_ref,
                timeout_s=cfg.locks.probe_timeout_s,
                min_git=cfg.locks.probe_merge_tree_min_git,
            )
            seen[(mine_ref, holder_ref)] = probe
        if probe.clean:
            optimistic.append(mine)
        else:
            kept.append((other_id, lz, (mine, theirs)))
    # A glob granted optimistic for one holder is NOT optimistic if another holder's pair
    # still clashes on it -- overlapped, not merely the same string, so a broad `src/**`
    # clean against one holder and a real conflict on `src/a.py` against another never half-
    # shares the file.
    kept_mine = [m for _o, _lz, (m, _t) in kept]
    optimistic = [
        g for g in dict.fromkeys(optimistic) if not any(GL.overlap(g, m) for m in kept_mine)
    ]
    return kept, optimistic


def holder_changed_paths(log: EventLog, it: Item) -> list[str] | None:
    """The paths the lease holder's item ``it`` has actually changed, or None when git
    cannot say (no worktree, unreadable): unknown never means "disjoint". Run only for a
    holder whose globs already clash, so the git reads cost a refusal, never a claim."""
    try:
        path = W.load_path(log.root, it.worktree) if it.worktree else None
        if path is None or not path.is_dir():
            return None
        return CH.changed_paths(path, it.base or W.default_branch(log.root))
    except Exception:
        return None


def _clash_text(
    log: EventLog, cfg: Config, state: State, it: Item, globs: list[str], now: float
) -> tuple[str, str, list[str]] | None:
    """(holder item, text naming it, globs left after dropping the clashing ones), or None
    when no requested glob overlaps another agent's live lease. The overlap is `claim`'s
    prefix rule (`_live_pairs`), not a comparison of the files the holder changed."""
    shared = _leases.shared_globs(cfg)
    mine = it.lease.holder if it.lease else ""
    line = line_key(state, it, cfg)
    first, parts, bad = "", [], set()
    for other_id, lz in unfinished_leases(state, cfg, now).items():
        other = state.items.get(other_id)
        if other_id == it.id or other is None or lz.holder == mine:
            continue  # itself or my own
        if line_key(state, other, cfg) != line:
            continue  # another release line is another branch: no clash
        pairs = _live_pairs(lz, globs, shared)
        if not pairs:
            continue
        listed = "; ".join(f"{a!r} overlaps {b!r}" for a, b in pairs)
        parts.append(f"held by {lz.holder} on {other_id} for {_age(now, lz)}: {listed}")
        first = first or other_id
        bad |= {a for a, _ in pairs}
    if not first:
        return None
    return first, " | ".join(parts), [g for g in globs if g not in bad]


def _age(now: float, lz: Lease) -> str:
    held = max(now - lz.acquired_at, 0)
    return (
        clock.fmt_age(held, "h", places=1)
        if held >= clock.AGE_UNITS["h"][0]
        else clock.fmt_age(held, "min")
    )


def _live_pairs(lz: Lease, globs: list[str], shared: list[str]) -> list[tuple[str, str]]:
    """The (mine, theirs) glob pairs that clash with ``lz``: the PREFIX rule `claim` applies
    (`glob_clash`, decision D-lease-overlap-only-by-break), so widening a claim by `update`
    cannot take a file a claim of it would be refused (bug B8111d43eea). It used to compare
    the files the holder had actually changed (`AD.real_overlap`), which let `update` take a
    file under a wildcard lease (`docs/**`) the holder had not yet touched and `claim` refused."""
    return conflicts(globs, lz.globs, shared)
