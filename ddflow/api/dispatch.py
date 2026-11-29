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
import uuid
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..adapters import digest as DG
from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.fsio import _read_nofollow as read_range_nofollow
from ..adapters.proc import current_pid
from ..config import Config
from ..core import clock as KLOCK
from ..core import outcome as O
from ..core.admission import glob_clashes
from ..core.events import Event
from ..core.graph import closure
from ..core.schedule import caps, needs_tree, open_slots
from ..infra import fsio as FS
from ..infra import procowner as PO
from ..services import dispatch as PLAN
from ..services import flowstate as FL
from ..services import harnessreg as HR
from ..services import lane_iolog_chain as TAIL
from ..services import lanes as LN
from ..services import leases as L
from ..services import orchestrator as ORCH
from ..services import verify as VERIFY
from ..services.dispatch import actions as ACT
from ..services.lanes import advise as AD
from ..services.lanes import launch_template as T
from ..services.lanes import owner as OW
from ..services.swarm import dispatch as D
from ..services.swarm import score
from ..services.swarm.score_config import Weights
from ._base import _load
from .briefing import agent_brief as _agent_brief
from .lane_chains import lane_chains
from .lifecycle.planning import plan_for
from .lifecycle.pull import _source as _lane_source
from .lifecycle.pull import _world_and_items
from .lifecycle.reservations import _reservation_hold, _resource_blocker

_FINGERPRINT_LENGTH = 24
_FINGERPRINT_CHARS = frozenset("0123456789abcdef")
_PENDING_MAX_BYTES = 4096

#: The two modes; `--tick` is `--plan` plus one lock-collapsed `dispatch.acted` event.
MODES = ("plan", "tick")


def _scope_ids(st, phase: str, phase_only: bool) -> set[str] | None:
    """Item ids in the phase and, unless hidden, its upstream dependency closure."""
    if not phase:
        return None
    scope = st.descendants(phase) | {phase}
    if phase_only:
        return scope
    with_deps = set(scope)
    for iid in scope:
        with_deps.update(closure(iid, lambda n: st.items[n].needs if n in st.items else ()))
    return with_deps


def _at_capacity(capacity, item, verb: str, reserved: frozenset[str]) -> bool:
    if capacity is None or verb not in {"recover", "resume", "fill"}:
        return False
    eligible = item is not None and item.id in reserved
    flight = (
        capacity.flight
        if eligible
        else (capacity.flight if capacity.ordinary_flight is None else capacity.ordinary_flight)
    )
    trees = (
        capacity.tree
        if eligible
        else (capacity.tree if capacity.ordinary_tree is None else capacity.ordinary_tree)
    )
    return flight <= 0 or ((item is None or needs_tree(item)) and trees <= 0)


def _at_conflict(state, cfg, item, controller: str, live: dict, offered: list, verb: str) -> bool:
    if item is None or verb not in {"recover", "resume", "fill"}:
        return False
    occupied = dict(live)
    for accepted in offered:
        if accepted is not None:
            occupied[accepted.id] = SimpleNamespace(resources=accepted.resources)
    if _resource_blocker(cfg, item, occupied) is not None:
        return True
    return bool(
        glob_clashes(state, cfg, item, item.globs, holder=controller, against="live", live=live)
        or glob_clashes(state, cfg, item, item.globs, against="offered", others=offered)
    )


def _consume_capacity(capacity, row: dict, item, reserved: frozenset[str]):
    work = row["verb"] in {"recover", "resume", "fill"}
    if capacity is None or row["state"] != "actionable" or not work:
        return capacity
    wants_tree = item is None or needs_tree(item)
    ordinary = item is None or item.id not in reserved
    ordinary_flight = capacity.ordinary_flight
    ordinary_tree = capacity.ordinary_tree
    remaining_flight = max(0, capacity.flight - 1)
    remaining_tree = capacity.tree - 1 if wants_tree else capacity.tree
    of = capacity.flight if ordinary_flight is None else ordinary_flight
    ot = capacity.tree if ordinary_tree is None else ordinary_tree
    if ordinary:
        of = max(0, of - 1)
        if wants_tree:
            ot = max(0, ot - 1)
    return replace(
        capacity,
        flight=remaining_flight,
        tree=remaining_tree,
        ordinary_flight=min(remaining_flight, of),
        ordinary_tree=min(remaining_tree, ot),
    )


def _admit_rows(
    cfg: Config,
    monitored: list[ORCH.Act],
    owner: str,
    now: float,
    remaining: dict[str, int] | None = None,
    repo: Path | None = None,
    recovery_blocks: dict[str, str] | None = None,
    capacity=None,
    state=None,
) -> list[dict]:
    """Render rows while applying scheduler capacity and glob admission in walk order."""
    slots, reserved, live = capacity or (None, frozenset(), {})
    offered = []
    rows = []
    for a in monitored:
        enabled = not ACT._disabled(cfg, a.verb) and not (
            a.verb == "resume" and cfg.lanes.auto_resume == "off"
        )
        item = state.items.get(a.item) if state is not None else None
        row = ORCH.action_row(
            cfg,
            a,
            owner=owner,
            now=now,
            remaining=(remaining or {}).get(a.item),
            repo=str(repo) if repo is not None else None,
            recovery_block=(recovery_blocks or {}).get(a.item, ""),
            capacity_blocked=not enabled
            or _at_capacity(slots, item, a.verb, reserved)
            or _at_conflict(state, cfg, item, owner, live, offered, a.verb),
        )
        if enabled:
            slots = _consume_capacity(slots, row, item, reserved)
            if row["state"] == "actionable" and row["verb"] in {"recover", "resume", "fill"}:
                offered.append(item)
        else:
            row["mode"] = "off"
        rows.append(row)
    return rows


def _foreign_recovery_blocks(log, cfg, repo, st, monitored, controller, now) -> dict[str, str]:
    """Measured reasons a foreign interrupted lease cannot use autonomous adoption."""
    foreign = {
        a.item for a in monitored if a.verb == "recover" and a.holder and a.holder != controller
    }
    if not foreign:
        return {}
    blocks = {}
    for rec in L.scan(log, cfg, repo, state=st, now=now, view=True):
        if rec.kind != "expired_lease" or rec.item not in foreign or rec.holder == controller:
            continue
        if getattr(rec, "adopted", False):
            blocks[rec.item] = (
                "The harness-owned worktree requires an explicit owner decision before "
                "re-leasing it (rec.adopted=true). No automatic retry is running."
            )
            continue
        if rec.salvageable is None:
            blocks[rec.item] = (
                "Recovery could not measure the worktree; inspect and salvage it before "
                "requesting approval. No automatic retry is running."
            )
        elif rec.dirty_files:
            blocks[rec.item] = (
                f"Recovery cannot adopt {rec.dirty_files} uncommitted file(s); inspect and "
                "salvage them before requesting approval. No automatic retry is running."
            )
    return blocks


def _admitted_start_items(actions: list[dict]) -> set[str]:
    return {
        row["item"]
        for row in actions
        if row["state"] == "actionable" and row["verb"] in {"recover", "resume", "fill"}
    }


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


def _index_dir(repo: Path) -> Path:
    return repo / ".ddflow" / "local" / "dispatch-state-v1"


def _shard_mark(log) -> list[list[Any]]:
    # Size alone cannot distinguish a larger restored shard from a forward append.
    # This remains one bounded tail read per shard, never a full history scan.
    return [list(shard) for shard in log.mark(clock=True).shards]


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
        return _complete_marker_locked(log, stream, done, pending)


def _complete_marker_locked(
    log, stream: dict[str, Any], done: Path, pending: Path | None = None
) -> bool:
    material = FS.read_json(done)
    if not isinstance(material, dict):
        material = {}
    audit = material.get("audit")
    if audit is None:
        audit = _recent_audit_locator(log, stream["fingerprint"])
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
    # Complete only after proving the event exists in the authoritative log. This is
    # never a way to cancel another process's still-unrecorded reservation.
    FS.atomic_write(done, json.dumps(material))
    if pending is not None:
        pending.unlink(missing_ok=True)
    FS.fsync_dir(done.parent)
    # Never install a pause value captured before this transaction. The bounded
    # marker check preserves warm reads; repair is confined to a stale/invalid mark.
    paused = _pause_state(log)
    if paused is None:
        _rebuild_index(log)
    else:
        _write_pause(log.root, log, paused, log.agent_id, mark=mark)
    return True


def _pending_document(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read and validate a bounded no-follow marker version."""
    raw = FS.read_regular_file_nofollow(path, limit=_PENDING_MAX_BYTES + 1)
    if raw is None or len(raw) > _PENDING_MAX_BYTES:
        return None, None
    try:
        material = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, None
    if not isinstance(material, dict):
        return None, None
    return material, DG.content_digest(raw)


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
    material, marker_fingerprint = _pending_document(pending)
    if material is None or not material.get("reservation_id"):
        return "unknown", None
    reservation = material.get("reservation")
    if not isinstance(reservation, dict) or type(reservation.get("pid")) is not int:
        return "unknown", marker_fingerprint
    if not all(
        isinstance(reservation.get(key), str) and reservation.get(key)
        for key in ("session", "boot_id", "pidns", "start")
    ):
        return "unknown", marker_fingerprint
    fields = ("session", "boot_id", "pidns", "host", "start")
    resident = _resident(log)
    same = (
        all(reservation.get(key) == getattr(resident, key) for key in fields)
        and reservation["pid"] == resident.pid
    )
    if same:
        return "ours", marker_fingerprint
    try:
        owner = PO.Instance(
            **{
                key: reservation.get(key, "")
                for key in ("session", "boot_id", "pidns", "host", "pid", "start")
            }
        )
    except (TypeError, ValueError):
        return "unknown", marker_fingerprint
    verdict, _why = PO.verdict(owner, resident)
    return verdict, marker_fingerprint


def _begin_tick(log, stream: dict[str, Any]) -> str | None:
    """Recover lost markers outside the append lock; serialize every marker mutation."""
    fingerprint = stream["fingerprint"]
    pending, done = _tick_paths(log.root, fingerprint)
    # An absent pair might mean that a completed audit lost its derived markers. The
    # authoritative search stays outside the writer lock; append-only history cannot
    # turn a positive result back into unaudited work.
    lost = (
        not pending.exists()
        and not done.exists()
        and fingerprint in ACT.acted_fingerprints(log.read_all())
    )
    with log.transaction():
        if lost:
            return "done"
        return _begin_tick_locked(log, stream)


def _begin_tick_locked(log, stream: dict[str, Any]) -> str | None:
    """Reserve only after source-of-truth checks and demonstrable reserver cleanup."""
    fingerprint = stream["fingerprint"]
    pending, done = _tick_paths(log.root, fingerprint)
    if done.exists():
        material = FS.read_json(done)
        if isinstance(material, dict) and material.get("fingerprint") not in {None, fingerprint}:
            return None
        audit = material.get("audit") if isinstance(material, dict) else None
        if not _audit_is_proven(log, fingerprint, audit):
            # Recover a legacy/malformed locator here; do not finalize the cached
            # completion twice. The decision transaction performs the marker write.
            _rebuild_index(log)
            refreshed = FS.read_json(done)
            audit = refreshed.get("audit") if isinstance(refreshed, dict) else None
        return "done" if _audit_is_proven(log, fingerprint, audit) else None
    if pending.exists():
        if fingerprint in ACT.acted_fingerprints(log.read_all()):
            return "done"
        state, marker_digest = _pending_process(log, pending)
        if state == "ours":
            return "reserve"
        if not state == "dead":
            return None
        if not _delete_if_same(pending, marker_digest):
            return None
        # A provably dead reservation was removed; fall through to a fresh reservation.
    try:
        FS.atomic_write(
            pending,
            json.dumps(
                {
                    "fingerprint": fingerprint,
                    "tick_id": stream["tick_id"],
                    "reservation_id": uuid.uuid4().hex,
                    "reservation": asdict(_resident(log)),
                }
            ),
            exclusive=True,
        )
    except FileExistsError:
        return None
    return "reserve"


def _write_pause(
    repo: Path, log, paused: bool, controller: str, *, mark: list[list[Any]] | None = None
) -> None:
    FS.atomic_write(
        _index_dir(repo) / "paused.json",
        json.dumps(
            {
                "paused": paused,
                "controller": controller,
                "mark": _shard_mark(log) if mark is None else mark,
            },
            sort_keys=True,
        ),
    )


def _rebuild_index(log) -> bool:
    """Rebuild one event snapshot and its cached mark under the same append transaction."""
    with log.transaction():
        repo = log.root
        events = log.read_all()
        mark = _shard_mark(log)
        for fingerprint, audit in _audit_locations(log).items():
            _pending, done = _tick_paths(repo, fingerprint)
            FS.atomic_write(
                done,
                json.dumps(
                    {
                        "fingerprint": fingerprint,
                        "tick_id": f"tick:{fingerprint}",
                        "audit": audit,
                        "mark": mark,
                    }
                ),
            )
        paused = ACT.is_paused(events)
        _write_pause(repo, log, paused, "migrated", mark=mark)
        FS.atomic_write(
            _index_dir(repo) / "ready.json",
            json.dumps({"schema": "dispatch-index@1", "covered": len(events)}),
        )
        return paused


def _audit_locator(path: Path, event: Event, offset: int, record: bytes) -> dict[str, Any]:
    return {
        "id": event.id or event.compute_id(),
        "shard": path.name,
        "offset": offset,
        "bytes": len(record),
        "digest": DG.content_digest(record),
    }


def _recent_audit_locator(log, fingerprint: str) -> dict[str, Any] | None:
    """Locate the just-appended audit line without reparsing its older shards."""
    try:
        data, size = TAIL.tail_bytes(log.shard, _PENDING_MAX_BYTES + 1)
        body = data[:-1] if data.endswith(b"\n") else data
        line = body.rsplit(b"\n", 1)[-1]
        event = Event.from_json(line.decode("utf-8"))
    except (
        AttributeError,
        IndexError,
        KeyError,
        OSError,
        TypeError,
        UnicodeDecodeError,
        ValueError,
    ):
        return None
    if event.kind != "dispatch.acted" or event.data.get("fingerprint") != fingerprint:
        return None
    return _audit_locator(log.shard, event, size - len(line) - int(data.endswith(b"\n")), line)


def _audit_window(log, locator: Any) -> tuple[Path, int, int, int] | None:
    """Validate the compact, bounded cursor without reading the shard body."""
    if not isinstance(locator, dict):
        return None
    offset, size = locator.get("offset"), locator.get("bytes")
    if type(offset) is not int or type(size) is not int:
        return None
    if offset < 0 or not 0 < size <= _PENDING_MAX_BYTES:
        return None
    shard = locator.get("shard")
    if not isinstance(shard, str) or Path(shard).name != shard:
        return None
    sizes = {name: file_size for name, file_size, _high in _shard_mark(log)}
    file_size = sizes.get(shard)
    if file_size is None or offset > file_size or size > file_size - offset:
        return None
    return _shard_file(log, shard), offset, size, file_size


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


def _audit_locations(log) -> dict[str, dict[str, Any]]:
    """One cold authoritative pass which also retains exact byte locations."""
    locations = {}
    for path in log.shards():
        raw = FS.read_regular_file_nofollow(path)
        if raw is None:
            raise OSError("authoritative audit shard could not be read")
        offset = 0
        for line in raw.splitlines(keepends=True):
            record = line[:-1] if line.endswith(b"\n") else line
            try:
                event = Event.from_json(record.decode("utf-8"))
            except (AttributeError, KeyError, TypeError, UnicodeDecodeError, ValueError):
                offset += len(line)
                continue
            if event.kind == "dispatch.acted":
                fingerprint = event.data.get("fingerprint")
                if isinstance(fingerprint, str) and fingerprint:
                    locations.setdefault(fingerprint, _audit_locator(path, event, offset, record))
            offset += len(line)
    return locations


def _append_only_forward(before: Any, log) -> bool:
    """Whether known shards only gained data, in an append-only writer model.

    The event log compacts by appending: every writer keeps old events unchanged. Missing
    shards or a size/lamport rewind demands reconstruction; unrelated note/claim appends
    do not force one. A malformed mark never gets accepted as proof (r-read-proof-validity).
    """
    if not isinstance(before, list) or not before:
        return False
    try:
        current = {name: (size, high) for name, size, high in _shard_mark(log)}
        previous = {name: (size, high) for name, size, high in before}
        return all(
            name in current
            and current[name][0] >= size_high[0]
            and current[name][1] >= size_high[1]
            for name, size_high in previous.items()
        )
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return False


def _shard_file(log, marker_name: str) -> Path:
    """Resolve LogMark's shard NAME to a live path; do not read a same-named other file."""
    expected = Path(marker_name).name
    for path in log.shards():
        if path.name == expected:
            return path
    raise FileNotFoundError(f"marked shard is no longer present: {expected!r}")


def _appended_events(path: Path, offset: int, size: int) -> list[Event] | None:
    """Parse one bounded appended window, or None when its prefix must be rebuilt."""
    if type(offset) is not int or type(size) is not int or min(offset, size) < 0 or size <= offset:
        return None
    if offset:
        appended, actual_size = TAIL.tail_bytes(path, size - offset + 1)
        if not appended.startswith(b"\n"):
            return None
        appended = appended[1:]
    else:
        appended, actual_size = TAIL.tail_bytes(path, size)
    if actual_size != size:
        return None
    events = []
    for line in appended.splitlines():
        try:
            events.append(Event.from_json(line.decode("utf-8")))
        except (AttributeError, KeyError, TypeError, UnicodeDecodeError, ValueError):
            continue
    return events


def _newer_pause_flag(log, before: Any, default: bool) -> bool | None:
    """Read only appended bytes after saved shard sizes; None means repair the prefix."""
    previous = {name: (size, high) for name, size, high in before}
    marks = _shard_mark(log)
    changed = [name for name, size, high in marks if previous.get(name) != (size, high)]
    dimensions = {name: size for name, size, _high in marks}
    candidates = []
    for name in changed:
        path = _shard_file(log, name)
        offset, high = previous.get(name, (0, 0))
        if type(high) is not int or high < 0:
            return None
        events = _appended_events(path, offset, dimensions[name])
        if events is None:
            return None
        for ev in events:
            if ev.kind == "dispatch.paused" and ev.subject == "dispatch":
                if type(ev.data.get("paused")) is not bool:
                    raise ValueError("malformed dispatch.paused flag in durable log")
                candidates.append(ev)
    if not candidates:
        return default
    return max(candidates, key=lambda ev: (ev.lamport, ev.ts)).data["paused"]


def _pause_state(log) -> bool | None:
    """Use a valid forward-compatible cached flag, or reconstruct under the append lock."""
    marker = FS.read_json(_index_dir(log.root) / "paused.json")
    if not isinstance(marker, dict) or type(marker.get("paused")) is not bool:
        return None
    before = marker.get("mark")
    if not _append_only_forward(before, log):
        return None
    if before != _shard_mark(log):
        return _newer_pause_flag(log, before, marker["paused"])
    return marker["paused"]


def _set_pause(log, cfg, st, controller: str, pause: bool | None) -> None:
    """Set/clear the replay-safe drain flag only when its value actually changes."""
    if pause is None:
        return
    if _pause_state(log) == pause:
        return
    with log.transaction():
        current = _pause_state(log)
        if current is None:
            current = _rebuild_index(log)
        if current != pause:
            log.append(
                "dispatch.paused",
                "dispatch",
                {"paused": pause, "controller": controller},
            )
            _write_pause(log.root, log, pause, controller)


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


def _fact_harness(facts: Any) -> Any:
    identifier = (
        facts.get("harness") if isinstance(facts, dict) else getattr(facts, "harness", None)
    )
    return HR.get(identifier) if identifier else None


def _row_harness(read: _Read, row: dict[str, Any], lane_facts: dict[str, Any]) -> Any:
    if row["lane"] in read.templates:
        return HR.get(read.templates[row["lane"]].harness)
    return _fact_harness(lane_facts.get(row["lane"]))


def _launch_allowed(
    lane: str, owners: dict[str, str], controller: str, *, fresh_control_session: bool = False
) -> bool:
    """Only actual owners constrain a fresh claim; ownerless labels are not live peers."""
    owner = owners.get(lane, "")
    if owner in {"", controller}:
        return True
    return fresh_control_session and owner in {"unowned", "adoptable:unowned"}


def _launches(
    read: _Read,
    lane_facts: dict[str, Any],
    owners: dict[str, str] | None = None,
    epochs: dict[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    withheld = ORCH.withheld_action_items(
        read.cfg, read.monitored, read.remaining, read.recovery_blocks
    )
    admitted = _admitted_start_items(read.monitored_rows)
    owners = owners or {}
    epochs = epochs or {}
    read.rows = [
        row
        for row in read.rows
        if row["item"] not in withheld
        and row["item"] in admitted
        and _launch_allowed(row["lane"], owners, read.me)
    ]
    launches = {
        row["item"]: {
            "lane": row["lane"],
            "brief": row["brief"],
            "harness": _row_harness(read, row, lane_facts),
        }
        for row in read.rows
    }
    # No launch template is required: `next`'s own ready fallback is a first-class refill.
    for action in read.monitored_rows:
        if action["verb"] == "fill" and action["state"] == "actionable":
            lane = str(action.get("lane") or read.me or "control-session")
            if not _launch_allowed(lane, owners, read.me, fresh_control_session=True):
                launches.setdefault(
                    action["item"],
                    {
                        "blocked": {
                            "requested_lane": lane,
                            "owner": owners.get(lane, ""),
                            "epoch": int(epochs.get(lane, 0)),
                        }
                    },
                )
                continue
            facts = lane_facts.get(lane)
            launches.setdefault(
                action["item"],
                {
                    "lane": lane,
                    "brief": _brief_text(read.repo, action["item"], lane, read.me)
                    if read.briefs
                    else "",
                    "harness": _fact_harness(facts),
                },
            )
    return launches


def _verification_rows(read: _Read) -> list[dict[str, Any]]:
    window = read.cfg.dispatch.verify_window_s
    if window <= 0 or read.cfg.dispatch.actions_max <= 0:
        return []
    completed: list[str] = []
    for ev in reversed(read.events):
        if (
            ev.kind != "item.completed"
            or ev.subject in completed
            or (read.scope_ids is not None and ev.subject not in read.scope_ids)
        ):
            continue
        item = read.st.items.get(ev.subject)
        if item is None or item.removed or item.state != "done" or not item.is_work:
            continue
        if not read.now - window <= KLOCK.epoch(ev.ts, default=read.now) <= read.now:
            continue
        completed.append(item.id)
        if len(completed) >= read.cfg.dispatch.actions_max:
            break
    rows: list[dict[str, Any]] = []
    for item_id in completed:
        report = VERIFY.check(read.repo, read.cfg, read.st, read.events, item_id)
        if not report.completed:
            continue
        row = ORCH.action_row(
            read.cfg,
            ORCH.Act("verify", item_id, f"completed in verify window: {report.verdict}"),
            owner=read.me,
            now=read.now,
            repo=str(read.repo),
        )
        row["verification"] = report.as_data()
        rows.append(row)
    return rows


def _owners(read: _Read) -> tuple[dict[str, str], dict[str, str], dict[str, int]]:
    view = OW.view(
        read.events,
        read.st,
        read.cfg,
        read.now,
        OW.current_instance(read.cfg),
        show_all=True,
    )
    owners: dict[str, str] = {}
    items: dict[str, str] = {}
    epochs: dict[str, int] = {}
    for row in view["rows"]:
        lane = row["lane"]
        cls = row["class"]
        owners[lane] = (
            read.me
            if cls == "mine"
            else (f"adoptable:{cls}" if cls in {"unowned", "orphan"} else (row["session"] or cls))
        )
        items[lane] = sorted(row.get("items") or [""])[0]
        epochs[lane] = int(row.get("epoch") or 0)
    return owners, items, epochs


def _stream(read: _Read) -> dict[str, Any]:
    owners, peer_items, epochs = _owners(read)
    scoped_moves = list(read.moves)
    moved = {move.lane for move in read.moves}
    # A controller sees every named peer but never counts or steers one as idle capacity.
    scoped_moves.extend(
        PLAN.Move("PEER", lane, "peer lane (read only)")
        for lane, owner in sorted(owners.items())
        if owner != read.me and lane not in moved
    )
    lane_facts = {lane.name: lane for lane in read.ledger}
    lane_facts.update(
        {
            lane: {"item": item}
            for lane, item in peer_items.items()
            if item and lane not in lane_facts
        }
    )
    return ACT.contract(
        read.cfg,
        [*read.monitored_rows, *_verification_rows(read)],
        rest=ACT.Rest(
            moves=scoped_moves,
            lanes=lane_facts,
            launches=_launches(read, lane_facts, owners, epochs),
            owners=owners,
            epochs=epochs,
            launches_remaining=read.launch_remaining,
            next_in_s=read.cfg.dispatch.next_check_s,
            paused=ACT.is_paused(read.events) or not read.cfg.dispatch.enabled,
            send_max_chars=read.cfg.dispatch.send_max_chars,
        ),
        controller=read.me,
        repo=read.repo,
    )


def _audit_tick(read: _Read, stream: dict[str, Any]) -> bool:
    # Reservation and bounded target-history recovery are computed outside the append lock
    # when possible; the audit append advances derived markers only in the guarded body.
    def attempt() -> dict[str, Any] | None:
        ready = _index_dir(read.repo) / "ready.json"
        if not ready.exists():
            with read.log.transaction():
                if not ready.exists():
                    _rebuild_index(read.log)
        paused = _pause_state(read.log)
        if paused is None:
            paused = _rebuild_index(read.log)
        decision = _begin_tick(read.log, stream)
        if decision is None:
            return None
        pending, done = _tick_paths(read.repo, stream["fingerprint"])
        return {"done": decision == "done", "pending": pending, "path": done, "paused": paused}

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
            if not _complete_marker(read.log, stream, done, pending):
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


def _dispatch_result(read: _Read, since: str) -> O.Outcome:
    stream = _stream(read)
    foreign = {row["lane"] for row in stream.get("peers") or []}
    read.move_rows = [row for row in read.move_rows if row.get("lane") not in foreign]
    read.move_rows = _allowed_resume_moves(read.move_rows, stream["actions"])
    _apply_drain(read)
    if since and not read.monitor_dirty and since == stream["fingerprint"]:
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
    if read.mode == "tick" and not stream["unchanged"] and not read.monitor_dirty:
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


def _allowed_resume_moves(move_rows, actions):
    """Project legacy steering only from the actions admitted by mode, off and the cap."""
    # Legacy mutating moves retain only automatic actionable work. Person-only
    # instructions stay in actions/question; wait inspection executes no work.
    admitted = {
        (row.get("lane"), row.get("item"), row.get("verb"))
        for row in actions
        if (
            (row.get("verb") == "wait" and row.get("mode") != "off")
            or (
                row.get("verb") != "wait"
                and row.get("mode") == "auto"
                and row.get("state") == "actionable"
            )
        )
    }
    verbs = {
        "RESUME": {"refill", "recover", "resume"},
        "YIELD": {"park"},
        "NUDGE": {"wait"},
    }

    def keep(move):
        required = verbs.get(str(move.get("verb") or "").upper(), {"wait"})
        return any(
            verb in required
            and (
                (lane and lane == move.get("lane"))
                or (not lane and item and item == move.get("item"))
            )
            for lane, item, verb in admitted
        )

    return [row for row in move_rows if keep(row)]


def _render(
    rows: list[dict],
    moves: list[dict],
    chain_rows: list[dict] | None = None,
    actions: list[dict] | None = None,
) -> str:
    """The human form: starts, bounded queue actions, steering, then the lane chains."""
    lines = [
        f"{i + 1}. {r['item']} -> {r['lane']}" + (f"  ({r['note']})" if r["note"] else "")
        for i, r in enumerate(rows)
    ]
    for a in actions or []:
        deadline = a.get("deadline_at", "-")
        budget = a.get("attempt_budget", 0)
        owner = a.get("owner", "control-session")
        lines.append(
            f"{a['verb']} {a.get('lane') or a['item']} [owner {owner}; deadline {deadline}; "
            f"budget {budget}; mode {a.get('mode', 'ask')}]: {a['next_call']['cli']}"
        )
    if moves:
        lines.append("steer " + "; ".join(f"{m['verb']} {m['lane']}" for m in moves))
    for c in chain_rows or []:
        if len(c["items"]) > 1 or c["after"]:
            wait = f"  (after {', '.join(c['after'])})" if c["after"] else ""
            lines.append(f"chain {c['id']}: {' > '.join(c['items'])}{wait}")
    return "\n".join(lines) if lines else "nothing to start now"
