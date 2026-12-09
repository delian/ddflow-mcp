"""`ddflow dispatch [--plan|--tick]` and MCP `ddflow_dispatch`: what to start now. Read.

DX-dispatch-plan. The read half of the planner: it reads the queue (`ddflow next`), the
fleet (lanes + templates + catalog) and the scheduler world, then asks the pure planner
(`services.dispatch.plan`) which items to start right now, in order, on which lane. Advise
only -- nothing starts and nothing is claimed. `--tick` records at most one `dispatch.acted`
per semantic fingerprint; `--pause/--resume` records the drain flag. The control session's
dispatch act itself remains the exact claim/recover/complete call in each action.

Read-only except the explicit tick audit and pause/resume flag writes. See dispatch@2.
"""

from __future__ import annotations

import json
import shlex
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ..adapters import digest as DG
from ..adapters import entropy as ENTROPY
from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.fsio_beneath import _read_nofollow as read_range_nofollow
from ..adapters.proc import current_pid
from ..config import Config
from ..core import outcome as O
from ..core.events import Event
from ..core.schedule import caps, open_slots
from ..infra import fsio as FS
from ..infra import procowner as PO
from ..services import dispatch as PLAN
from ..services import flowstate as FL
from ..services import lane_iolog_chain as TAIL
from ..services import lanes as LN
from ..services import leases as L
from ..services import orchestrator as ORCH
from ..services.dispatch import actions as ACT
from ..services.lanes import advise as AD
from ..services.lanes import launch_template as T
from ..services.lanes import owner as OW
from ..services.swarm import dispatch as D
from ..services.swarm import score
from ..services.swarm.score_config import Weights
from ._base import _load
from .dispatch_admission import (
    _admit_rows,
    _admitted_start_items,
    _foreign_recovery_blocks,
    _scope_ids,
)
from .dispatch_pause import (
    _PENDING_MAX_BYTES,
    _append_only_forward,
    _audit_locations,
    _audit_locator,
    _audit_window,
    _bounded_tick_attempt,
    _cold_error,
    _ColdProofUnavailable,
    _complete_pause_evidence,
    _encode_marker,
    _index_dir,
    _make_pause_proof,
    _marker_limit,
    _newer_pause_flag,
    _pause_state,
    _pause_transition,
    _pause_with_transition,
    _prepare_tick_state,
    _rebuild_marker_index,
    _recent_audit_locator,
    _record_pause_flag,
    _shard_file,
    _shard_mark,
    _unreserved_audit,
    _verified_pause_checkpoint,
    _within_marker_budget,
)
from .dispatch_pause import (
    _read_audit_window as _read_audit_bytes,
)
from .dispatch_projection import (
    _allowed_resume_moves,
    _bounded_result_view,
    _brief_text,
    _fact_harness,
    _launch_allowed,
    _owners,
    _render,
    _requires_audit,
    _valid_cursor,
)
from .dispatch_projection import _launches as _projection_launches
from .dispatch_projection import _stream as _projection_stream
from .dispatch_reservation import _delete_done_if_same as _reservation_delete_done
from .dispatch_reservation import (
    _done_tick,
    _observable_reservation,
    _pending_absent,
    _pending_blocked_view,
    _pending_document,
    _proof_wait_stream,
    _reservation_for_completion,
)
from .dispatch_reservation import _pending_process as _classify_pending
from .dispatch_reservation import _pending_wait_action as _reservation_wait_action
from .lane_chains import lane_chains
from .lifecycle.planning import plan_for
from .lifecycle.pull import _source as _lane_source
from .lifecycle.pull import _world_and_items
from .lifecycle.reservations import _reservation_hold

_FINGERPRINT_LENGTH = 24
_FINGERPRINT_CHARS = frozenset("0123456789abcdef")
#: The two modes; `--tick` is `--plan` plus one lock-collapsed `dispatch.acted` event.
MODES = ("plan", "tick")
_TICK_MUTEX = threading.RLock()

__all__ = [
    "OW",
    "TAIL",
    "_PENDING_MAX_BYTES",
    "Event",
    "L",
    "_admit_rows",
    "_admitted_start_items",
    "_append_only_forward",
    "_audit_locator",
    "_audit_window",
    "_fact_harness",
    "_foreign_recovery_blocks",
    "_launch_allowed",
    "_launches",
    "_owners",
    "_pause_state",
    "_pause_transition",
    "_pending_document",
    "_scope_ids",
    "_shard_file",
    "dispatch",
    "enabled",
]


def enabled(repo: Path) -> bool:
    """Whether dispatch service work is allowed by config and the hard-stop file."""
    return Config.load(repo).dispatch.enabled and not ACT.stop_path(repo).exists()


def _with_legacy_view(stream: dict[str, Any], *, mode: str = "plan") -> dict[str, Any]:
    """Keep the pre-existing JSON read fields beside the versioned action stream."""
    return {
        "mode": mode,
        "free": 0,
        "limit": 0,
        "starts": [],
        "moves": [],
        "chains": {"chains": []},
        **stream,
        "text": _render([], [], [], stream.get("actions") or []),
    }


def _resident(log) -> PO.Instance:
    pid = current_pid()
    return PO.Instance(
        session=log.agent_id,
        boot_id=PO.boot_id(),
        pidns=PO.pid_namespace(),
        host=PO.hostname(),
        pid=pid,
        start=PO.proc_start(pid),
    )


def _tick_paths(repo: Path, fingerprint: str) -> tuple[Path, Path]:
    if len(fingerprint) != _FINGERPRINT_LENGTH or not set(fingerprint) <= _FINGERPRINT_CHARS:
        raise ValueError(f"invalid dispatch fingerprint in index: {fingerprint[:40]!r}")
    parent = _index_dir(repo) / fingerprint[:2]
    return parent / f"{fingerprint}.pending", parent / f"{fingerprint}.json"


def _state_ports(log):
    return {
        "rebuild": lambda: _rebuild_index(log),
        "audit_is_proven": _audit_is_proven,
        "audit_locations": _audit_locations,
        "locate_recent": _recent_audit_locator,
        "begin_locked": _begin_tick_locked,
        "newer_pause": _newer_pause_flag,
        "tick_paths": _tick_paths,
        "verified_pause": _verified_pause_checkpoint,
        "write_pause": _write_pause,
    }


def _complete_marker(log, stream: dict[str, Any], done: Path, pending: Path | None = None) -> bool:
    if stream.get("_audit_tick_prepared") is True:
        # After preflight only bounded proof is permitted inside the fallback lock.
        with log.transaction():
            return _complete_marker_locked(
                log, stream, done, pending, stream.get("_pause_checkpoint")
            )
    stream = _prepare_tick_state(log, stream, _state_ports(log), done, reuse_checkpoint=True)
    if stream is None:
        return False
    with log.transaction():
        return _complete_marker_locked(log, stream, done, pending, stream["_pause_checkpoint"])


@_within_marker_budget
def _complete_marker_locked(
    log,
    stream: dict[str, Any],
    done: Path,
    pending: Path | None = None,
    checkpoint: dict | None = None,
) -> bool:
    material = _pending_document(done, limit=_marker_limit(log.root))[0]
    if not isinstance(material, dict):
        material = {}
    audit = material.get("audit")
    if audit is None:
        audit = stream.get("_audit_locator") or _recent_audit_locator(log, stream["fingerprint"])
    if not _audit_is_proven(log, stream["fingerprint"], audit):
        # Cold repair belongs to _prepare_tick_state, before this transaction.
        return False
    mark = _shard_mark(log)
    reservation_fingerprint, matches = _reservation_for_completion(material, stream, pending)
    if not matches:
        return False
    # Publish the binding before retiring the exact pending version, so a crash in that
    # window remains recoverable without deleting a differently-versioned reservation.
    material.update(
        {
            "fingerprint": stream["fingerprint"],
            "tick_id": stream["tick_id"],
            "audit": audit,
            "mark": mark,
            "reservation_digest": reservation_fingerprint,
        }
    )
    if checkpoint is None:
        checkpoint = {}
    paused = checkpoint.get("paused")
    if type(paused) is not bool:
        return False
    FS.atomic_write(done, _encode_marker(log, material))
    FS.fsync_dir(done.parent)
    # Reuse the decision's verified checkpoint. Only the bounded appended window
    # may need revalidation while this transaction is held.
    if checkpoint.get("current_mark") != mark:
        paused = _pause_with_transition(log, checkpoint, _newer_pause_flag)
    if paused is None:
        return False
    _write_pause(log.root, log, paused, log.agent_id, checkpoint=checkpoint)
    if pending is not None:
        _delete_if_same(pending, reservation_fingerprint)
    return True


def _delete_if_same(
    pending: Path, fingerprint: str | None, *, limit: int = _PENDING_MAX_BYTES
) -> bool:
    """Unlink only the exact earlier bounded document version."""
    if not pending.exists():
        return True
    _current, actual = _pending_document(pending, limit=limit)
    if actual is None:
        return False
    if actual != fingerprint:
        return False
    pending.unlink(missing_ok=True)
    return True


def _delete_done_if_same(log, pending: Path, fingerprint: str | None) -> bool:
    return _reservation_delete_done(log, pending, fingerprint, _delete_if_same, _marker_limit)


def _pending_process(log, pending: Path) -> tuple[str, str | None]:
    return _classify_pending(log, pending, _resident(log))


def _begin_tick(log, stream: dict[str, Any]) -> str | None:
    """Use bounded warm checks, then reconcile older audits outside the append lock."""
    prepared = _prepare_tick_state(log, stream, _state_ports(log), reuse_checkpoint=True)
    if prepared is None:
        return None
    stream.update(prepared)
    fingerprint = stream["fingerprint"]
    pending, done = _tick_paths(log.root, fingerprint)
    for _attempt in range(2):
        with log.transaction():
            decision = _begin_tick_locked(log, stream)
            if decision is not None:
                return decision
            before = _shard_mark(log)
            pending_version = None
            if pending.exists():
                _state, pending_version = _pending_process(log, pending)
        if done.exists():
            if _rebuild_index(log, fingerprint=fingerprint) is None:
                return None
            with log.transaction():
                return _begin_tick_locked(log, stream)
        try:
            audits = _audit_locations(log)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return None
        with log.transaction():
            if before != _shard_mark(log):
                continue
            if pending.exists():
                _state, version = _pending_process(log, pending)
                if version != pending_version:
                    continue
            return _begin_tick_locked(
                log,
                stream,
                reconciliation={
                    "audit": audits.get(fingerprint),
                    "mark": DG.of_obj(before, algo="sha256"),
                },
            )
    return None


def _begin_tick_locked(
    log, stream: dict[str, Any], reconciliation: dict[str, Any] | None = None
) -> str | None:
    """Reserve only after a warm result or explicitly revalidated cold reconciliation."""
    fingerprint = stream["fingerprint"]
    pending, done = _tick_paths(log.root, fingerprint)
    if done.exists():
        return _done_tick(log, done, fingerprint, _audit_is_proven)
    pending_state, pending_digest = _pending_process(log, pending)
    stream["_reservation_digest"] = pending_digest
    audit = _recent_audit_locator(log, fingerprint)
    if not _audit_is_proven(log, fingerprint, audit) and reconciliation is not None:
        audit = reconciliation["audit"]
    if _audit_is_proven(log, fingerprint, audit):
        proof_stream = {**stream, "_audit_locator": audit}
        done_result = _complete_marker_locked(
            log, proof_stream, done, pending, stream.get("_pause_checkpoint")
        )
        return "done" if done_result else None
    if pending.exists():
        if pending_state == "ours":
            return "reserve" if reconciliation is not None else None
        if pending_state != "dead" or reconciliation is None:
            return None
        if not _delete_if_same(pending, pending_digest):
            return None
        # A provably dead reservation was removed; fall through to a fresh reservation.
    if reconciliation is None:
        return None
    resident = asdict(_resident(log))
    if not _observable_reservation(resident):
        return _unreserved_audit(log, stream, reconciliation)
    marker = json.dumps(
        {
            "fingerprint": fingerprint,
            "tick_id": stream["tick_id"],
            "reservation_id": ENTROPY.DEFAULT.uuid4().replace("-", ""),
            "reservation": resident,
        }
    )
    try:
        FS.atomic_write(pending, marker, exclusive=True)
    except FileExistsError:
        return None
    stream["_reservation_digest"] = DG.content_digest(marker.encode("utf-8"))
    return "reserve"


def _write_pause(
    repo: Path,
    log,
    paused: bool,
    controller: str,
    *,
    mark: list[list[Any]] | None = None,
    checkpoint: dict | None = None,
    transition: dict | None = None,
) -> None:
    if checkpoint is not None and "proof" in checkpoint:
        shards, proof = checkpoint["mark"], checkpoint["proof"]
    else:
        shards = _shard_mark(log) if mark is None else mark
        proof = _make_pause_proof(log, shards)
    if transition is None and checkpoint is not None:
        if type(checkpoint.get("transition")) is not dict:
            raise ValueError("checkpoint lacks a validated winning pause transition")
        transition = checkpoint["transition"]
    elif transition is None:
        transition = _pause_transition(log.read_all(snapshot=False))
    if transition is None and paused is False:
        # An absence computed from parsed history is valid evidence; a missing legacy
        # pointer above can never be promoted into this evidence by the writer.
        transition = {"absent": True, "paused": False}
    record = {"paused": paused, "controller": controller, "mark": shards, "proof": proof}
    if transition is not None:
        record["transition"] = transition
    FS.atomic_write(_index_dir(repo) / "paused.json", _encode_marker(log, record, sort_keys=True))


def _rebuild_index(log, *, fingerprint: str | None = None) -> bool | None:
    """Compute a cold index outside the lock, or return rebuild unavailability."""
    try:
        return _rebuild_marker_index(
            log,
            {
                "audit_locations": _audit_locations,
                "pause_proof": _make_pause_proof,
                "tick_paths": _tick_paths,
                "write_pause": _write_pause,
                "delete_if_same": _delete_if_same,
                "delete_done_if_same": lambda path, digest: _delete_done_if_same(log, path, digest),
                "reservation_for_completion": _reservation_for_completion,
            },
            fingerprint,
        )
    except (OSError, ValueError):
        return None


def _read_audit_window(log, window: tuple[Path, int, int, int]) -> bytes | None:
    """Preserve the facade's validator and original no-follow reader injection point."""
    return _read_audit_bytes(log, window, reader=read_range_nofollow)


def _audit_is_proven(log, fingerprint: str, locator: Any) -> bool:
    """Verify the exact event line named by its byte offset and digest."""
    try:
        window = _audit_window(log, locator)
        if window is None:
            return False
        record = _read_audit_window(log, window)
        if record is None or DG.content_digest(record) != locator.get("digest"):
            return False
        event = Event.from_json(record.decode("utf-8"))
    except (KeyError, TypeError, ValueError, UnicodeDecodeError, AttributeError):
        return False
    return (
        event.kind == "dispatch.acted"
        and (not event.id or event.id == event.compute_id())
        and event.data.get("fingerprint") == fingerprint
        and isinstance(locator.get("id"), str)
        and (event.id or event.compute_id()) == locator["id"]
    )


def _set_pause(log, cfg, st, controller: str, pause: bool | None) -> str:
    return (
        "" if pause is None else _record_pause_flag(log, cfg, controller, pause, _state_ports(log))
    )


@dataclass
class _Read:
    """The planner/monitor products consumed by the dispatch@2 result assembly."""

    log: Any
    cfg: Config
    st: Any
    repo: Path
    mode: str
    briefs: bool
    now: float
    me: str
    rows: list[dict[str, Any]]
    move_rows: list[dict[str, Any]]
    monitored: list[Any]
    remaining: dict[str, int]
    recovery_blocks: dict[str, dict[str, Any]]
    monitored_rows: list[dict[str, Any]]
    events: list[Any]
    free: int
    parallel: Any
    templates: dict[str, Any]
    ledger: list[Any]
    moves: list[Any]
    lane_plan: dict[str, Any]
    scope_ids: set[str] | None
    launch_remaining: int
    slot_shares: int = 0
    reserved: int = 0
    live: dict[str, Any] | None = None
    monitor_dirty: bool = False


def dispatch(
    repo: Path,
    *,
    mode: str = "plan",
    phase: str = "",
    agent: str = "",
    phase_only: bool = False,
    item: str = "",
    briefs: bool = True,
    now: float | None = None,
    since: str = "",
    pause: bool | None = None,
) -> O.Outcome:
    """The plan. ``mode`` is ``plan`` (advise) or ``tick`` (advise + one event)."""
    if mode not in MODES:
        return O.failed("dispatch", f"unknown mode {mode!r}: one of {', '.join(MODES)}")
    log, cfg, st = _load(repo, agent)
    now = CLOCK.wall() if now is None else now
    me = cfg.agent.id or log.agent_id
    if ACT.stop_path(repo).exists():
        stream = ACT.contract(
            cfg,
            [],
            rest=ACT.Rest(killed=True, next_in_s=cfg.dispatch.next_check_s),
            controller=me,
            repo=repo,
        )
        return O.refused(
            "dispatch",
            f"dispatch is stopped by {ACT.stop_path(repo)}; inspect it before resuming",
            **_with_legacy_view(stream, mode=mode),
        )
    try:
        checkpoint_error = _set_pause(log, cfg, st, me, pause)
    except _ColdProofUnavailable as exc:
        stream = _proof_wait_stream(cfg, me, repo, since=since)
        return O.nothing("dispatch", str(exc), **_with_legacy_view(stream, mode=mode))
    except ValueError as exc:
        stream = ACT.contract(cfg, [], controller=me, repo=repo)
        return O.refused("dispatch", str(exc), **_with_legacy_view(stream, mode=mode))
    if checkpoint_error:
        transition = "paused" if pause else "resumed"
        reason = (
            f"Dispatch {transition} in the event log. The pause checkpoint could not be "
            f"updated ({checkpoint_error})."
        )
        stream = _proof_wait_stream(
            cfg, me, repo, reason=reason, kind="pause_checkpoint", since=since
        )
        data = _with_legacy_view(stream, mode=mode)
        data["text"] = f"{reason}\n{data['text']}"
        return O.ok("dispatch", **data)
    p = plan_for(
        repo,
        log,
        cfg,
        st,
        purpose="offer",
        phase=phase,
        agent=me,
        phase_only=phase_only,
        now=now,
    )
    parallel = FL.limit_for(repo, cfg, st, log.read_all)
    live = st.active_leases(now, cfg.lease.grace_s)
    c = caps(st, cfg, live, parallel)  # the two caps in force, counted across the queue
    slot_shares, reserved = open_slots(
        st, cfg, live, sorted(live), c.limit, c.flight_slots, c.tree_slots
    )
    free = max(0, min(c.flight_slots, c.tree_slots))
    ids = [i.id for i in p.ready]

    w = Weights.from_config(cfg)
    templates, _notes = T.load(Path(repo) / cfg.swarm.launch_templates_file)
    lanes: list[score.Lane] = []
    for name in sorted(templates):
        src = _lane_source(repo, cfg, st, name, now)
        if D.gaps(src):
            continue
        lanes.append(D.lane_of(name, src))

    world, items = _world_and_items(log.read_all(), cfg, st, ids, phase, now)
    starts, _ = PLAN.fill(items, lanes, world, free, w)

    offer = plan_for(repo, log, cfg, st, purpose="view", agent=me, now=now)
    events = log.read_all()

    ledger = LN.build(events, st, cfg, now, offer)
    moves = PLAN.steer(AD(ledger, parallel, max_moves=cfg.lanes.advise_max))

    move_rows = [{"verb": m.verb, "lane": m.lane, "text": m.text} for m in moves]
    rows = [
        {
            "item": s.item,
            "agent": s.lane,
            "lane": s.lane,
            "claim": f"ddflow claim {shlex.quote(s.item)}",
            "globs": list(s.globs),
            "note": s.note,
            "brief": _brief_text(repo, s.item, s.lane, me) if briefs else "",
        }
        for s in starts
    ]
    lane_plan = lane_chains(st, cfg, p.ready)
    if item:
        scope = _scope_ids(st, item, phase_only) if item in st.items else {item}
    else:
        scope = _scope_ids(st, phase, phase_only)
    monitored = ORCH.monitor(
        cfg,
        st,
        agent=me,
        now=now,
        live=live,
        scope=scope,
        admission=(_reservation_hold(repo, st, cfg, me, now), parallel),
    )
    remaining = ORCH.remaining_resume_attempts(events, cfg, now)
    recovery_blocks = _foreign_recovery_blocks(log, cfg, repo, st, monitored, me, now)
    # A dirty/stopped tick gets a reconciliation read, not another monitor service action.
    # A plain plan remains useful for enabling/reporting the controller's next step.
    monitor_dirty = mode == "tick" and not enabled(repo)
    read = _Read(
        log=log,
        cfg=cfg,
        st=st,
        repo=repo,
        mode=mode,
        briefs=briefs,
        now=now,
        me=me,
        rows=rows,
        move_rows=move_rows,
        monitored=monitored,
        remaining=remaining,
        recovery_blocks=recovery_blocks,
        monitored_rows=_admit_rows(
            cfg,
            monitored,
            me,
            now,
            remaining,
            repo,
            recovery_blocks,
            capacity=(slot_shares, reserved, live),
            state=st,
        ),
        events=events,
        free=free,
        parallel=parallel,
        templates=templates,
        ledger=ledger,
        moves=moves,
        lane_plan=lane_plan,
        scope_ids=scope,
        launch_remaining=ORCH.remaining_launches(events, cfg, now),
        slot_shares=slot_shares,
        reserved=reserved,
        live=live,
        monitor_dirty=monitor_dirty,
    )
    return _dispatch_result(read, since)


def _launches(
    read: _Read,
    lane_facts: dict[str, Any],
    owners: dict[str, str] | None = None,
    epochs: dict[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    return _projection_launches(read, lane_facts, owners, epochs, _brief_text)


def _stream(read: _Read) -> dict[str, Any]:
    return _projection_stream(read, brief_text=_brief_text)


def _refresh_pause_projection(read: _Read, stream: dict[str, Any]) -> bool | None:
    """Refresh outside the transaction; return authoritative pause or None on bad evidence."""
    current = read.log.read_all()
    if not ACT.valid_pause_evidence(current):
        return None
    previous = getattr(read, "events", None)
    previous_paused = ACT.is_paused(previous) if previous is not None else None
    read.events = current
    paused = ACT.is_paused(current)
    if previous_paused is not None and paused != previous_paused:
        if not paused and (original := vars(read).get("_undrained")):
            read.rows, read.move_rows, read.lane_plan = original
        stream.update(_stream(read))
        _apply_drain(read)
        _legacy_mode_projection(read, stream)
    return paused


def _audit_tick(read: _Read, stream: dict[str, Any]) -> bool | None:
    with _TICK_MUTEX:
        return _audit_tick_inner(read, stream)


def _audit_tick_inner(read: _Read, stream: dict[str, Any]) -> bool | None:
    # Reject malformed durable pause evidence before any existing-done fast path replaces
    # authoritative state. Only the exact boolean forms are permitted.
    events = getattr(read, "events", None)
    if events is not None and not events:
        # An explicitly supplied empty projection may be stale. Legacy direct callers
        # without that field still go through bounded preparation and reconciliation.
        events = read.log.read_all()
    events = [] if events is None else events
    if not _complete_pause_evidence(read.log, events):
        return None
    if stream["fingerprint"] in ACT.acted_fingerprints(events):
        # A proved tick is recovered, never re-emitted, even if its derived marker failed.
        # This is also the guard for direct callers, not just tick_blocker.
        return _recover_acted_tick(read, stream)
    if not (_index_dir(read.repo) / "ready.json").exists() and _rebuild_index(read.log) is None:
        return None

    # Compute the cold index before the decide callback leads into an append transaction.
    # The audit append advances derived markers only in the guarded body.
    for _ in range(read.cfg.dispatch.tick_attempts):
        projection_paused = _refresh_pause_projection(read, stream)
        if projection_paused is None:
            return None
        prepared = _prepare_tick_state(read.log, stream, _state_ports(read.log))
        if prepared is None:
            return None
        stream.update(prepared)
        # Full history repair precedes this decision callback. A contended fallback
        # may only repeat the bounded check, never rediscover cold evidence there.
        outer_decision = _begin_tick(read.log, stream)
        if outer_decision is None:
            continue
        with read.log.decide_then_append(
            lambda projection_paused=projection_paused, outer_decision=outer_decision: (
                _bounded_tick_attempt(
                    read, stream, projection_paused, outer_decision, _state_ports(read.log)
                )
            )
        ) as decision:
            if decision is None:
                continue
            pending, done = decision["pending"], decision["path"]
            if not decision["done"]:
                # THE AUDIT COMMITS BEFORE the derived done marker. A competing reader
                # must never see a durable completion without its durable audit.
                read.log.append(
                    "dispatch.acted",
                    "dispatch",
                    {
                        "fingerprint": stream["fingerprint"],
                        "tick_id": stream["tick_id"],
                        "controller": read.me,
                        "state": stream["state"],
                        "actions": len(stream["actions"]),
                    },
                )
            # The lock which yielded this decision stays held through every
            # marker/pause write, including an already-done no-op audit.
            call_stream = {
                **stream,
                "_pause_checkpoint": decision["checkpoint"],
                "_audit_tick_prepared": True,
            }
            if not _complete_marker(read.log, call_stream, done, pending):
                # The durable audit is already committed. Never append a second one:
                # the authoritative recovery route must repair this marker/reservation.
                return False
            return True
    return False


def _pending_wait_action(read: _Read, stream: dict[str, Any]) -> dict[str, Any] | None:
    return _reservation_wait_action(
        read,
        stream,
        {"tick_paths": _tick_paths, "pending_document": _pending_document},
    )


def _legacy_mode_projection(read: _Read, stream: dict[str, Any]) -> None:
    """Use configured off modes while retaining existing two-argument helper seams."""
    modes = getattr(read.cfg.dispatch, "act", {}) or {}
    if getattr(_allowed_resume_moves, "__code__", None) and getattr(
        _allowed_resume_moves.__code__, "co_argcount", 0
    ) >= len(("move_rows", "actions", "action_modes")):
        read.move_rows = _allowed_resume_moves(read.move_rows, stream["actions"], modes)
    else:
        read.move_rows = _allowed_resume_moves(read.move_rows, stream["actions"])


def _apply_drain(read: _Read) -> None:
    """A drain covers the legacy projections too, not just dispatch@2 actions."""
    if not (ACT.is_paused(read.events) or not read.cfg.dispatch.enabled):
        return
    vars(read).setdefault("_undrained", (read.rows, read.move_rows, read.lane_plan))
    read.rows = []
    read.move_rows = [row for row in read.move_rows if row.get("verb") != "RESUME"]
    read.lane_plan = {"chains": []}


def _recover_acted_tick(read: _Read, stream: dict[str, Any]) -> bool:
    if not _index_dir(read.repo).is_dir() or _refresh_pause_projection(read, stream) is None:
        return False
    fingerprint = stream["fingerprint"]
    if fingerprint not in ACT.acted_fingerprints(read.events):
        return False
    checkpoint = _verified_pause_checkpoint(
        read.log, lambda: _rebuild_index(read.log, fingerprint=fingerprint)
    )
    if checkpoint is None:
        return False
    stream["_pause_checkpoint"] = checkpoint
    pending, done = _tick_paths(read.repo, fingerprint)
    if _done_tick(read.log, done, fingerprint, _audit_is_proven):
        _retire_bound_reservation(read.log, pending, done)
        return True
    if _rebuild_index(read.log, fingerprint=fingerprint) is None:
        return False
    return _done_tick(read.log, done, fingerprint, _audit_is_proven) is not None


def _retire_bound_reservation(log, pending: Path, done: Path) -> None:
    """Drop a leftover pending reservation only when the proven done marker names its exact version."""
    if not pending.exists():
        return
    material = _pending_document(done, limit=_marker_limit(log.root))[0]
    binding = material.get("reservation_digest") if isinstance(material, dict) else None
    if isinstance(binding, str):
        _delete_if_same(pending, binding)


def _tick_blocker(read: _Read, stream: dict[str, Any], since: str) -> O.Outcome | None:
    try:
        if _audit_tick(read, stream):
            return None
        pending, _done = _tick_paths(read.repo, stream["fingerprint"])
        if action := _pending_wait_action(read, stream):
            data = _bounded_result_view(read, stream)
            _pending_blocked_view(data, action, since)
            data["text"] = _render([], [], [], data["actions"])
            return O.nothing(
                "dispatch",
                f"pending tick reservation cannot be proven finished: {pending}; audit unavailable",
                **data,
            )
        if _pending_absent(pending) and _recover_acted_tick(read, stream):
            return None
    except OSError:
        pass
    proof = _proof_wait_stream(read.cfg, read.me, read.repo, since=since)
    return O.nothing(
        "dispatch", str(_cold_error(read.cfg)), **_with_legacy_view(proof, mode=read.mode)
    )


def _dispatch_result(read: _Read, since: str) -> O.Outcome:
    stream = _stream(read)
    foreign = {row["lane"] for row in stream.get("peers") or []}
    read.move_rows = [row for row in read.move_rows if row.get("lane") not in foreign]
    _legacy_mode_projection(read, stream)
    _apply_drain(read)
    if _valid_cursor(read, since, stream.get("fingerprint")):
        stream["unchanged"] = True
        stream["actions"] = []
        stream["actions_omitted"] = stream["actions_total"]
        read.rows = []
        read.move_rows = []
    if (
        _requires_audit(read, stream)
        and (blocked := _tick_blocker(read, stream, since)) is not None
    ):
        return blocked
    data = _bounded_result_view(read, stream)
    if read.monitor_dirty:
        return O.nothing("dispatch", "tick disabled; reconciliation only", **data)
    return O.ok("dispatch", **data)
