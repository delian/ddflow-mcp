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
from ..adapters.fsio import _read_nofollow as read_range_nofollow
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
from .briefing import agent_brief as _agent_brief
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
    _index_dir,
    _make_pause_proof,
    _newer_pause_flag,
    _pause_state,
    _pause_transition,
    _rebuild_marker_index,
    _recent_audit_locator,
    _shard_file,
    _shard_mark,
)
from .dispatch_projection import (
    _allowed_resume_moves,
    _fact_harness,
    _launch_allowed,
    _owners,
    _render,
)
from .dispatch_projection import _launches as _projection_launches
from .dispatch_projection import _stream as _projection_stream
from .dispatch_reservation import _pending_document
from .dispatch_reservation import _pending_process as _classify_pending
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
    "L",
    "_admit_rows",
    "_admitted_start_items",
    "_append_only_forward",
    "_audit_locator",
    "_fact_harness",
    "_foreign_recovery_blocks",
    "_launch_allowed",
    "_launches",
    "_owners",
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


def _complete_marker(log, stream: dict[str, Any], done: Path, pending: Path | None = None) -> bool:
    # The optimistic decide callback and post-append finalization share this lock.
    # Neither may observe/delete another writer's still-unrecorded reservation.
    with log.transaction():
        return _complete_marker_locked(log, stream, done, pending, stream.get("_pause_checkpoint"))


def _complete_marker_locked(
    log,
    stream: dict[str, Any],
    done: Path,
    pending: Path | None = None,
    checkpoint: dict | None = None,
) -> bool:
    material = FS.read_json(done)
    if not isinstance(material, dict):
        material = {}
    audit = material.get("audit")
    if audit is None:
        audit = stream.get("_audit_locator") or _recent_audit_locator(log, stream["fingerprint"])
    if not _audit_is_proven(log, stream["fingerprint"], audit):
        _rebuild_index(log)
        refreshed = FS.read_json(done)
        if isinstance(refreshed, dict):
            material.update(refreshed)
        audit = material.get("audit")
    if not _audit_is_proven(log, stream["fingerprint"], audit):
        return False
    mark = _shard_mark(log)
    material.update(
        {
            "fingerprint": stream["fingerprint"],
            "tick_id": stream["tick_id"],
            "audit": audit,
            "mark": mark,
        }
    )
    # Validate this exact reservation first. Retire it only after the completed marker
    # is durable, so interruption can recover the audit rather than replay it.
    reservation_fingerprint = stream.get("_reservation_digest")
    if (
        pending is not None
        and pending.exists()
        and _pending_document(pending)[1] != reservation_fingerprint
    ):
        return False
    FS.atomic_write(done, json.dumps(material))
    FS.fsync_dir(done.parent)
    if pending is not None:
        _delete_if_same(pending, reservation_fingerprint)
    # Reuse only the decision's verified checkpoint; otherwise repair from the log.
    if checkpoint is None:
        checkpoint = {}
    paused = checkpoint.get("paused")
    if type(paused) is not bool:
        paused = _pause_state(log, checkpoint)
    elif checkpoint.get("current_mark") != mark:
        paused = _newer_pause_flag(
            log, checkpoint["current_mark"], paused, checkpoint.get("transition")
        )
    if paused is None:
        return _rebuild_index(log) is not None
    _write_pause(log.root, log, paused, log.agent_id, checkpoint=checkpoint)
    return True


def _delete_if_same(pending: Path, fingerprint: str | None) -> bool:
    """Unlink only the exact earlier version; another reserver's work disappears never."""
    if not pending.exists():
        return True
    _current, actual = _pending_document(pending)
    if actual is None:
        return False
    if actual != fingerprint:
        return False
    pending.unlink(missing_ok=True)
    return True


def _pending_process(log, pending: Path) -> tuple[str, str | None]:
    return _classify_pending(log, pending, _resident(log))


def _begin_tick(log, stream: dict[str, Any]) -> str | None:
    """Use bounded warm checks, then reconcile older audits outside the append lock."""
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
            if _rebuild_index(log) is None:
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
                reconciliation={"audit": audits.get(fingerprint)},
            )
    return None


def _begin_tick_locked(
    log, stream: dict[str, Any], reconciliation: dict[str, Any] | None = None
) -> str | None:
    """Reserve only after a warm result or explicitly revalidated cold reconciliation."""
    fingerprint = stream["fingerprint"]
    pending, done = _tick_paths(log.root, fingerprint)
    if done.exists():
        material = FS.read_json(done)
        if (
            isinstance(material, dict)
            and material.get("fingerprint") is not None
            and material.get("fingerprint") != fingerprint
        ):
            return None
        audit = material.get("audit") if isinstance(material, dict) else None
        if not _audit_is_proven(log, fingerprint, audit):
            # The outer recovery loop repairs this snapshot without an outer append lock.
            return None
        return "done" if _audit_is_proven(log, fingerprint, audit) else None
    pending_state, pending_digest = _pending_process(log, pending)
    stream["_reservation_digest"] = pending_digest
    audit = _recent_audit_locator(log, fingerprint)
    if not _audit_is_proven(log, fingerprint, audit) and reconciliation is not None:
        audit = reconciliation["audit"]
    if _audit_is_proven(log, fingerprint, audit):
        proof_stream = {**stream, "_audit_locator": audit}
        return "done" if _complete_marker_locked(log, proof_stream, done, pending) else None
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
    marker = json.dumps(
        {
            "fingerprint": fingerprint,
            "tick_id": stream["tick_id"],
            "reservation_id": ENTROPY.DEFAULT.uuid4().replace("-", ""),
            "reservation": asdict(_resident(log)),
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
        transition = checkpoint.get("transition")
    record = {"paused": paused, "controller": controller, "mark": shards, "proof": proof}
    if transition is not None:
        record["transition"] = transition
    FS.atomic_write(_index_dir(repo) / "paused.json", json.dumps(record, sort_keys=True))


def _rebuild_index(log) -> bool | None:
    """Compute a cold index outside the lock, or return rebuild unavailability."""
    try:
        return _rebuild_marker_index(
            log,
            {
                "audit_locations": _audit_locations,
                "pause_proof": _make_pause_proof,
                "tick_paths": _tick_paths,
                "write_pause": _write_pause,
            },
        )
    except (OSError, ValueError):
        return None


def _read_audit_window(log, window: tuple[Path, int, int, int]) -> bytes | None:
    """Read one validated window, with the preceding newline when it has one."""
    path, offset, size, file_size = window
    try:
        if offset:
            data, actual = read_range_nofollow(path, offset - 1, size + 1)
            if actual != file_size or not data.startswith(b"\n"):
                return None
            data = data[1:]
        else:
            data, actual = read_range_nofollow(path, 0, size)
        if actual != file_size or len(data) < size:
            return None
    except OSError:
        return None
    return data[:size]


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
        and event.data.get("fingerprint") == fingerprint
        and isinstance(locator.get("id"), str)
        and (event.id or event.compute_id()) == locator["id"]
    )


def _cold_error(cfg: Any) -> ValueError:
    delay = cfg.dispatch.next_check_s
    return ValueError(
        "cold dispatch proof could not be revalidated after two bounded rebuild attempts; "
        f"retry recheck in {delay}s without overwriting durable state"
    )


def _set_pause(log, cfg, st, controller: str, pause: bool | None) -> None:
    """Set/clear the replay-safe drain flag only when its value actually changes."""
    if pause is None:
        return
    pause_checkpoint = {}
    cached_pause = _pause_state(log, pause_checkpoint)
    if cached_pause is None:
        if _rebuild_index(log) is None:
            raise _cold_error(cfg)
        pause_checkpoint = {}
        cached_pause = _pause_state(log, pause_checkpoint)
    if cached_pause == pause:
        return
    with log.transaction():
        if pause_checkpoint.get("current_mark") != _shard_mark(log):
            pause_checkpoint = {}
        current = pause_checkpoint.get("paused")
        if type(current) is not bool:
            current = _pause_state(log, pause_checkpoint)
        if current is None:
            current = _rebuild_index(log)
            pause_checkpoint = {}
        if current != pause:
            appended = log.append(
                "dispatch.paused",
                "dispatch",
                {"paused": pause, "controller": controller},
            )
            _write_pause(
                log.root,
                log,
                pause,
                controller,
                checkpoint=pause_checkpoint,
                transition=_pause_transition([appended]),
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
        _set_pause(log, cfg, st, me, pause)
    except ValueError as exc:
        stream = ACT.contract(cfg, [], controller=me, repo=repo)
        return O.refused("dispatch", str(exc), **_with_legacy_view(stream, mode=mode))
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


def _audit_tick(read: _Read, stream: dict[str, Any]) -> bool | None:
    with _TICK_MUTEX:
        return _audit_tick_inner(read, stream)


def _audit_tick_inner(read: _Read, stream: dict[str, Any]) -> bool | None:
    # Reject malformed durable pause evidence before any existing-done fast path replaces
    # authoritative state. Only the exact boolean forms are permitted.
    events = getattr(read, "events", None)
    if events is None:
        events = read.log.read_all()
    if not ACT.valid_pause_evidence(events):
        return None
    if not (_index_dir(read.repo) / "ready.json").exists() and _rebuild_index(read.log) is None:
        return None

    # Compute the cold index before the decide callback leads into an append transaction.
    # The audit append advances derived markers only in the guarded body.
    def attempt() -> dict[str, Any] | None:
        ready = _index_dir(read.repo) / "ready.json"
        if not ready.exists():
            with read.log.transaction():
                if not ready.exists():
                    _rebuild_index(read.log)
        pause_checkpoint = {}
        paused = _pause_state(read.log, pause_checkpoint)
        if paused is None:
            if _rebuild_index(read.log) is None:
                return None
            pause_checkpoint = {}
            paused = _pause_state(read.log, pause_checkpoint)
        decision = _begin_tick(read.log, stream)
        if decision is None:
            return None
        pending, done = _tick_paths(read.repo, stream["fingerprint"])
        return {
            "done": decision == "done",
            "pending": pending,
            "path": done,
            "checkpoint": pause_checkpoint if type(paused) is bool else None,
        }

    for _ in range(read.cfg.dispatch.tick_attempts):
        with read.log.decide_then_append(attempt) as decision:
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
            call_stream = {**stream, "_pause_checkpoint": decision["checkpoint"]}
            if not _complete_marker(read.log, call_stream, done, pending):
                continue
            return True
    return False


def _pending_wait_action(read: _Read, stream: dict[str, Any]) -> dict[str, Any]:
    fingerprint = stream["fingerprint"]
    pending, _done = _tick_paths(read.repo, fingerprint)
    marker = FS.read_json(pending)
    if not isinstance(marker, dict):
        marker = {}
    owner = marker.get("reservation") if isinstance(marker.get("reservation"), dict) else {}
    who = {
        key: owner.get(key, "") for key in ("session", "boot_id", "pidns", "host", "pid", "start")
    }
    why = (
        f"pending tick reservation {fingerprint} cannot be proven finished. Inspect its reserver "
        f"before retrying; never remove/replace a live or unobservable reservation. Retry once after "
        f"{read.cfg.dispatch.next_check_s}s when provably finished or already durably acted."
    )
    evidence = [
        {
            "kind": "pending_reservation",
            "fingerprint": fingerprint,
            "reservation_id": str(marker.get("reservation_id") or ""),
            "path": str(pending),
            "reserver": who,
        }
    ]
    args = {"view": "owners"}
    cli = ACT._target("ddflow lanes owners", args, read.me, read.repo)
    return {
        "schema": "dispatch_action@2",
        "id": f"wait:reservation:{fingerprint}",
        "verb": "wait",
        "mode": "ask",
        "state": "waiting_operator",
        "lane": "",
        "item": "",
        "owner": "operator",
        "why": why,
        "evidence": evidence,
        "actor": dict(ACT.ACTOR),
        "blocker": {"kind": "pending_reservation", "detail": why, "reserver": who},
        "question": why,
        "attempt_budget": 1,
        "retry_after_s": read.cfg.dispatch.next_check_s,
        "next_call": ACT._call(cli, "ddflow_lanes", args),
    }


def _apply_drain(read: _Read) -> None:
    """A drain covers the legacy projections too, not just dispatch@2 actions."""
    if not (ACT.is_paused(read.events) or not read.cfg.dispatch.enabled):
        return
    read.rows = []
    read.move_rows = [row for row in read.move_rows if row.get("verb") != "RESUME"]
    read.lane_plan = {"chains": []}


def _valid_cursor(read: _Read, since: str, fingerprint: str) -> bool:
    if not since:
        return False
    return bool(
        not read.monitor_dirty
        and since == fingerprint
        and ACT.valid_pause_evidence(read.events)
    )


def _requires_audit(read: _Read, stream: dict[str, Any]) -> bool:
    """Allow tick auditing, or any unknown pause state that must not release work."""
    events = getattr(read, "events", None)
    if events is None:
        events = read.log.read_all()
    return (
        (read.mode == "tick" or not ACT.valid_pause_evidence(events))
        and not stream["unchanged"]
        and not read.monitor_dirty
    )


def _dispatch_result(read: _Read, since: str) -> O.Outcome:
    stream = _stream(read)
    foreign = {row["lane"] for row in stream.get("peers") or []}
    read.move_rows = [row for row in read.move_rows if row.get("lane") not in foreign]
    read.move_rows = _allowed_resume_moves(read.move_rows, stream["actions"])
    _apply_drain(read)
    if _valid_cursor(read, since, stream.get("fingerprint")):
        stream["unchanged"] = True
        stream["actions"] = []
        read.rows = []
        read.move_rows = []
    admitted = {
        action["item"]
        for action in stream["actions"]
        if action.get("mode") == "auto"
        and action.get("state") == "actionable"
        and action["verb"] in {"refill", "recover", "resume"}
    }
    read.rows = [row for row in read.rows if row["item"] in admitted]
    data: dict[str, Any] = {
        "mode": read.mode,
        "free": read.free,
        "limit": read.parallel.limit,
        "starts": read.rows,
        "moves": read.move_rows,
        "chains": read.lane_plan,
        **stream,
        "text": _render(read.rows, read.move_rows, read.lane_plan["chains"], stream["actions"]),
    }
    if _requires_audit(read, stream):
        if not _audit_tick(read, stream):
            data["state"] = "blocked"
            total = int(data["actions_total"])
            data["actions"] = (
                []
                if read.cfg.dispatch.act.get("wait") == "off"
                else [_pending_wait_action(read, stream)]
            )
            data["actions_total"] = total + len(data["actions"])
            data["actions_omitted"] = total
            data["starts"] = []
            data["moves"] = []
            data["chains"] = {"chains": []}
            data["text"] = _render([], [], [], data["actions"])
            blocked_fp = ACT.fingerprint(data["actions"], data["peers"], "blocked", data["caps"])
            data["fingerprint"] = blocked_fp
            data["tick_id"] = f"tick:{blocked_fp}"
            pending, _done = _tick_paths(read.repo, stream["fingerprint"])
            # The pending marker still names the original semantic stream. Only the blocked,
            # actionless outcome's cursor changes; it must not swallow the later recovery.
            return O.nothing(
                "dispatch",
                f"pending tick reservation cannot be proven finished: {pending}; audit unavailable",
                **data,
            )
    if read.monitor_dirty:
        return O.nothing("dispatch", "tick disabled; reconciliation only", **data)
    return O.ok("dispatch", **data)


def _brief_text(repo: Path, item: str, for_agent: str, agent: str) -> str:
    """The launch brief for the lane to run ``item`` (`services.agent_brief`); "" when it
    could not render. The brief is the DX-agent-brief the start asks for, and it is where
    the pin-file rule is stated (decisions over these files), so a start row carries both."""
    brief = _agent_brief(repo, item=item, for_agent=for_agent, agent=agent)
    return brief.data.get("brief") or "" if not brief.exit else ""
