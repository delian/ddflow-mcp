"""Bounded shard marks, incremental pause reads and cold audit locations."""

from __future__ import annotations

import inspect
import json
from functools import wraps
from pathlib import Path
from typing import Any

from ..adapters import digest as DG
from ..adapters.fsio_beneath import _read_nofollow as read_range_nofollow
from ..config import Config
from ..core.events import Event
from ..infra import fsio as FS
from ..services import lane_iolog_chain as TAIL
from ..services.dispatch import actions as ACT

_PAUSE_PROOF = "sha256-prefix-v1"
_PENDING_MAX_BYTES = 4096
_BUDGET_ERROR = "derived checkpoint exceeds dispatch.derived_marker_max_bytes"


def _marker_limit(repo) -> int:
    """The finite derived-marker byte budget from the existing configuration layers."""
    return Config.load(repo).dispatch.derived_marker_max_bytes


def _encode_marker(log, value, *, sort_keys=False) -> str:
    """Encode a marker within its hard budget, never publishing an oversized document."""
    text = FS.encode_json_bounded(value, limit=_marker_limit(log.root), sort_keys=sort_keys)
    if text is None:
        raise ValueError(f"{_BUDGET_ERROR}; retry only with a higher finite configured budget")
    return text


def _within_marker_budget(writer):
    """Translate only derived-marker budget overflow into an unavailable result."""

    @wraps(writer)
    def guarded(*args, **kwargs):
        try:
            return writer(*args, **kwargs)
        except ValueError as error:
            if str(error).startswith(_BUDGET_ERROR):
                return False
            raise

    return guarded


def _pending_document(
    path: Path, *, limit: int = _PENDING_MAX_BYTES
) -> tuple[dict[str, Any] | None, str | None]:
    """Read a validated no-follow marker, using a caller-scoped byte budget."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ValueError("marker limit must be a non-negative integer")
    raw = FS.read_regular_file_nofollow(path, limit=limit + 1)
    if raw is None or len(raw) > limit:
        return None, None
    try:
        material = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return None, None
    if not isinstance(material, dict):
        return None, None
    return material, DG.content_digest(raw)


def _index_dir(repo: Path) -> Path:
    return repo / ".ddflow" / "local" / "dispatch-state-v1"


def _shard_mark(log) -> list[list[Any]]:
    # Size alone cannot distinguish a larger restored shard from a forward append.
    # This remains one bounded tail read per shard, never a full history scan.
    return [list(shard) for shard in log.mark(clock=True).shards]


def _read_shard_mark(log) -> list[list[Any]] | None:
    try:
        return _shard_mark(log)
    except (OSError, ValueError):
        return None


def _audit_locator(path: Path, event: Event, offset: int, record: bytes) -> dict[str, Any]:
    return {
        "id": event.id or event.compute_id(),
        "shard": path.name,
        "offset": offset,
        "bytes": len(record),
        "digest": DG.content_digest(record),
    }


def _recent_audit_locator(log, fingerprint: str) -> dict[str, Any] | None:
    """Locate a just-appended audit line without reparsing older shards."""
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


def _audit_limit(log) -> int:
    """Keep rootless test doubles on the legacy bound; real logs use their configured budget."""
    root = getattr(log, "root", None)
    return _marker_limit(root) if root is not None else _PENDING_MAX_BYTES


def _audit_window(log, locator: Any) -> tuple[Path, int, int, int] | None:
    """Validate the compact, bounded cursor without reading the shard body."""
    if not isinstance(locator, dict):
        return None
    offset, size_bound = locator.get("offset"), locator.get("bytes")
    if type(offset) is not int or type(size_bound) is not int:
        return None
    # Pending reservations are intentionally smaller than legitimate derived audit artifacts.
    if offset < 0 or not 0 < size_bound <= _audit_limit(log):
        return None
    shard = locator.get("shard")
    if not isinstance(shard, str) or Path(shard).name != shard:
        return None
    try:
        sizes = {name: size for name, size, _high in _shard_mark(log)}
        file_size = sizes.get(shard)
        if file_size is None or offset > file_size or size_bound > file_size - offset:
            return None
        path = _shard_file(log, shard)
        framing, observed_size = read_range_nofollow(path, offset + size_bound, 1)
        if observed_size != file_size or framing != b"\n":
            return None
        return path, offset, size_bound, file_size
    except (OSError, TypeError, ValueError, IndexError, AttributeError):
        return None


def _audit_locations(log) -> dict[str, dict[str, Any]]:
    """One cold authoritative pass which also retains exact byte locations."""
    locations = {}
    for path in log.shards():
        raw = FS.read_regular_file_nofollow(path)
        if raw is None:
            raise OSError("authoritative audit shard could not be read")
        offset = 0
        chunks = raw.split(b"\n")
        for index, chunk in enumerate(chunks):
            if index == len(chunks) - 1 and not raw.endswith(b"\n"):
                # Keep earlier completed records; an unterminated tail is not authoritative.
                break
            terminated = chunk + b"\n"  # Preserve old LF line lengths/digest offsets.
            record = terminated[:-1] if terminated.endswith(b"\n") else terminated
            if not record.strip():
                offset += len(terminated)
                continue
            try:
                event = Event.from_json(record.decode("utf-8"))
            except (AttributeError, KeyError, TypeError, UnicodeDecodeError, ValueError) as error:
                offset += len(terminated)
                raise ValueError("authoritative shard contains an unparseable record") from error
            if event.kind == "dispatch.acted" and event.id and event.id != event.compute_id():
                offset += len(terminated)
                raise ValueError("dispatch audit id does not match its content")
            fingerprint = event.data.get("fingerprint")
            if isinstance(fingerprint, str) and fingerprint in ACT.acted_fingerprints([event]):
                locations.setdefault(fingerprint, _audit_locator(path, event, offset, record))
            offset += len(terminated)
    return locations


def _complete_pause_evidence(log, events: Any) -> bool:
    """Incomplete parsing and malformed pause flags are unknown, not permission to act."""
    return not getattr(log, "skipped_lines", 0) and ACT.valid_pause_evidence(events)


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


def _prefix_is_forward(log, before: Any) -> bool:
    """Allow an empty bootstrap, otherwise require preservation of marked shards."""
    return not before or _append_only_forward(before, log)


def _shard_file(log, marker_name: str) -> Path:
    """Resolve LogMark's shard NAME to a live path; do not read a same-named other file."""
    expected = Path(marker_name).name
    for path in log.shards():
        if path.name == expected:
            return path
    raise FileNotFoundError(f"marked shard is no longer present: {expected!r}")


def _make_pause_proof(log, mark: Any) -> dict[str, Any]:
    """Digest consumed prefixes; warm preparation does this before its transaction."""
    digests = {}
    for name, size, _high in mark:
        digest = FS.digest_regular_file_nofollow(_shard_file(log, name), upto=size)
        if digest is None:
            raise OSError(f"pause checkpoint shard could not be digested: {name!r}")
        digests[name] = digest
    return {"format": _PAUSE_PROOF, "digests": digests}


def _pause_file_tokens(log, mark: Any) -> dict[str, tuple[int, ...]] | None:
    """Cheaply identify every marked regular file for optimistic revalidation."""
    tokens = {}
    try:
        for name, _size, _high in mark:
            token = FS.regular_file_token_nofollow(_shard_file(log, name), upto=_audit_limit(log))
            if token is None:
                return None
            tokens[name] = token
    except (OSError, ValueError, TypeError, IndexError, AttributeError):
        return None
    return tokens


def _pause_prefix_matches(log, before: Any, proof: Any) -> bool:
    """License a warm pause read only by the exact bytes of every persisted prefix."""
    try:
        if not isinstance(before, list) or not isinstance(proof, dict):
            return False
        if proof.get("format") != _PAUSE_PROOF or not isinstance(proof.get("digests"), dict):
            return False
        digests = proof["digests"]
        shards = {name: (size, high) for name, size, high in before}
        if set(shards) != set(digests):
            return False
        for name, (size, _high) in shards.items():
            expected = digests[name]
            if type(size) is not int or size < 0 or not isinstance(expected, str):
                return False
            actual = FS.digest_regular_file_nofollow(_shard_file(log, name), upto=size)
            if actual != expected:
                return False
        return True
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return False


def _appended_events(
    path: Path, offset: int, size: int, *, limit: int = _PENDING_MAX_BYTES
) -> list[Event] | None:
    """Parse one bounded appended window, or None when its prefix must be rebuilt."""
    if type(offset) is not int or type(size) is not int or min(offset, size) < 0 or size <= offset:
        return None
    # A legitimate audit can exceed the small reservation cap; appended scans
    # use the separately configured derived-artifact budget, never an unbounded read.
    if size - offset > limit:
        return None
    try:
        if offset:
            appended, actual_size = TAIL.tail_bytes(path, size - offset + 1)
            if not appended.startswith(b"\n"):
                return None
            appended = appended[1:]
        else:
            appended, actual_size = TAIL.tail_bytes(path, size)
    except (OSError, TypeError, ValueError, IndexError, AttributeError):
        return None
    if actual_size != size or not appended.endswith(b"\n"):
        return None  # a valid JSON fragment is not yet an authoritative JSONL record.
    events = []
    for line in appended.split(b"\n"):
        if not line.strip():
            continue
        try:
            event = Event.from_json(line.decode("utf-8"))
            if event.id and event.compute_id() != event.id:
                return None
            events.append(event)
        except (
            AttributeError,
            KeyError,
            TypeError,
            UnicodeDecodeError,
            ValueError,
            json.JSONDecodeError,
        ):
            return None
    return events


def _pause_ticket(event: Event) -> tuple[int, str, str]:
    if type(event.lamport) is not int or event.lamport < 0:
        raise ValueError("malformed pause event lamport")
    identifier = event.id or event.compute_id()
    if not isinstance(identifier, str) or not identifier:
        raise ValueError("malformed pause event id")
    if not isinstance(event.agent, str):
        raise ValueError("malformed pause event agent")
    return event.lamport, event.agent, identifier


def _pause_transition(events: Any) -> dict[str, Any] | None:
    for event in reversed(list(events)):
        if event.kind == "dispatch.paused":
            if type(event.data.get("paused")) is not bool:
                raise ValueError("malformed pause event flag in authoritative replay")
            lamport, _author, identifier = _pause_ticket(event)
            return {
                "lamport": lamport,
                "agent": event.agent,
                "id": identifier,
                "paused": event.data["paused"],
            }
    # Fully parsed history with no flags is a proven absence, not unreadable evidence.
    return {"absent": True, "paused": False}


def _saved_transition(value: Any) -> tuple[int | str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        return ()
    if value.get("absent") is True and value.get("paused") is False:
        # A verified snapshot of no pause event predates every real pause event.
        # Do not confuse omitted legacy proof with this explicit closing checkpoint.
        return -1, "", "no-pause-event"
    known = (value.get("lamport"), value.get("agent"), value.get("id"))
    if (
        type(known[0]) is not int
        or known[0] < 0
        or not isinstance(known[1], str)
        or not isinstance(known[2], str)
        or not known[2]
    ):
        return ()
    return known


def _pause_event_candidate(event, name, previous, known):
    if event.kind != "dispatch.paused" or event.subject != "dispatch":
        return ()
    # A malformed clock cannot license any event; a legacy clock cannot license an
    # out-of-band shard on which no previous ordering was observed (r-read-proof-validity).
    if known == () or (name not in previous and known is None):
        return None
    if type(event.data.get("paused")) is not bool:
        raise ValueError("malformed dispatch.paused flag in durable log")
    return (event,)


def _oversized_unknown_shard(
    name: str, previous: dict, offset: int, size: int, *, limit: int = _PENDING_MAX_BYTES
) -> bool:
    return name not in previous and size - offset > limit


def _newer_pause_flag(
    log, before: Any, default: bool, saved_transition: Any = None, checkpoint=None
) -> bool | None:
    """Read appended flags which cannot predate the saved authoritative transition."""
    known = _saved_transition(saved_transition)
    try:
        previous = {name: (size, high) for name, size, high in before}
        marks = _shard_mark(log)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return None
    if not _prefix_is_forward(log, before):
        return None
    changed = [name for name, size, high in marks if previous.get(name) != (size, high)]
    dimensions = {name: size for name, size, _high in marks}
    candidates = []
    for name in changed:
        try:
            path = _shard_file(log, name)
        except OSError:
            return None
        offset, high = previous.get(name, (0, 0))
        if type(high) is not int or high < 0:
            return None
        # A first oversized shard has no bounded, previously ordered read to
        # advance safely. Its cold reconstruction is not performed in this lock.
        if _oversized_unknown_shard(name, previous, offset, dimensions[name]):
            return None
        events = _appended_events(path, offset, dimensions[name], limit=_audit_limit(log))
        if events is None:
            return None
        for ev in events:
            candidate = _pause_event_candidate(ev, name, previous, known)
            if candidate is None:
                return None
            candidates.extend(candidate)
    if not candidates:
        return default
    latest = max(candidates, key=_pause_ticket)
    ticket = _pause_ticket(latest)
    if checkpoint is not None and (known is None or ticket > known):
        checkpoint["transition"] = _pause_transition([latest])
    if known is not None and ticket <= known:
        return default
    return latest.data["paused"]


def _pause_with_transition(log, checkpoint: dict, fn) -> bool | None:
    """Call a real or legacy pause validator with a matching transition sink when supported."""
    parameters = inspect.signature(fn).parameters
    kwargs = {}
    if "checkpoint" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    ):
        kwargs["checkpoint"] = checkpoint
    return fn(
        log,
        checkpoint["current_mark"],
        checkpoint["paused"],
        checkpoint.get("transition"),
        **kwargs,
    )


def _bounded_tick_attempt(read, stream, projection_paused: bool, expected_decision: str, tools):
    """Revalidate one prepared decision using only bounded mark/tail and marker work."""
    if not (_index_dir(read.repo) / "ready.json").exists():
        return None
    checkpoint = dict(stream["_pause_checkpoint"])
    try:
        paused = _pause_with_transition(read.log, checkpoint, tools["newer_pause"])
        if paused is None:
            return None
        if paused != projection_paused:
            return None
        checkpoint["paused"] = paused
        stream["_pause_checkpoint"] = checkpoint
        bounded = tools["begin_locked"](read.log, stream, {"audit": stream.get("_audit_locator")})
        if bounded == "done":
            kind = "done"
        elif expected_decision == bounded and bounded in {"reserve", "unreserved"}:
            kind = "reserve"
        else:
            return None
    except ValueError:
        return None
    pending, done = tools["tick_paths"](read.repo, stream["fingerprint"])
    return {
        "done": kind == "done",
        "pending": pending,
        "path": done,
        "checkpoint": checkpoint if type(paused) is bool else None,
    }


def _unreserved_audit(log, stream, reconciliation) -> str | None:
    """Verify the preflight absence proof when no durable owner can be named."""
    expected = reconciliation.get("mark", stream.get("_unreserved_mark"))
    marks = _read_shard_mark(log)
    if marks is None or expected != DG.of_obj(marks, algo="sha256"):
        return None
    stream["_unreserved_mark"] = expected
    return "unreserved"


class _ColdProofUnavailable(ValueError):
    """Cold proof unavailable within the existing bounded rebuild attempt budget."""


def _cold_error(cfg: Any) -> ValueError:
    delay = cfg.dispatch.next_check_s
    return _ColdProofUnavailable(
        "cold dispatch proof could not be revalidated after two bounded rebuild attempts; "
        f"retry recheck in {delay}s without overwriting durable state"
    )


def _verified_pause_checkpoint(log, rebuild) -> dict | None:
    """Validate pause evidence BEFORE entering the append transaction."""
    for _ in range(2):
        checkpoint = {}
        paused = _pause_state(log, checkpoint)
        if type(paused) is bool:
            current = checkpoint.get("current_mark")
            if checkpoint.get("mark") != current:
                try:
                    checkpoint = {
                        **checkpoint,
                        "mark": current,
                        "proof": _make_pause_proof(log, current),
                    }
                except (OSError, ValueError, TypeError):
                    return None
            return checkpoint
        marks = _read_shard_mark(log)
        if marks is None:
            return None
        if not marks:
            if rebuild() is None:
                return None
            # Reread the checkpoint constructed from authoritative history. In particular,
            # an empty verified prefix has a winning "absent" transition, not a None one.
            continue
        if rebuild() is None:
            return None
    return None


def _record_pause_flag(log, cfg, controller: str, pause: bool, tools) -> str:
    """Record a changed flag and report any derived checkpoint failure after it lands."""
    checkpoint = tools["verified_pause"](log, tools["rebuild"])
    if checkpoint is None:
        raise _cold_error(cfg)
    if checkpoint["paused"] == pause:
        return ""
    with log.transaction():
        current = checkpoint["paused"]
        marks = _read_shard_mark(log)
        if marks is None:
            raise _cold_error(cfg)
        if checkpoint.get("current_mark") != marks:
            current = _pause_with_transition(log, checkpoint, tools["newer_pause"])
        if type(current) is not bool:
            raise _cold_error(cfg)
        if current == pause:
            return ""
        checkpoint["paused"] = current
        event = log.append(
            "dispatch.paused", "dispatch", {"paused": pause, "controller": controller}
        )
        try:
            tools["write_pause"](
                log.root,
                log,
                pause,
                controller,
                checkpoint=checkpoint,
                transition=_pause_transition([event]),
            )
        except (OSError, ValueError) as exc:
            # Readers can reconstruct the flag from the authoritative log.
            return str(exc) or type(exc).__name__
    return ""


def _prepare_tick_state(log, stream, tools, done: Path | None = None, *, reuse_checkpoint=False):
    """Prepare bounded validation outside callback transactions, preserving facade ports."""
    if not (_index_dir(log.root) / "ready.json").exists() and tools["rebuild"]() is None:
        return None
    checkpoint = stream.get("_pause_checkpoint")
    if not (
        reuse_checkpoint and isinstance(checkpoint, dict) and type(checkpoint.get("paused")) is bool
    ):
        checkpoint = _verified_pause_checkpoint(log, tools["rebuild"])
        if checkpoint is None:
            return None
    stream = {**stream, "_pause_checkpoint": checkpoint}
    if done is None:
        return stream
    material = _pending_document(done, limit=_marker_limit(log.root))[0]
    locator = stream.get("_audit_locator")
    if locator is None and isinstance(material, dict):
        locator = material.get("audit")
    if locator is None:
        locator = tools["locate_recent"](log, stream["fingerprint"])
    fingerprint = stream["fingerprint"]
    if not tools["audit_is_proven"](log, fingerprint, locator):
        try:
            locator = tools["audit_locations"](log).get(fingerprint)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            locator = None
    return {**stream, "_audit_locator": locator}


def _pause_state(log, checkpoint: dict | None = None) -> bool | None:
    """Return a verified pause value and optionally the exact proof that licensed it."""
    marker = _pending_document(_index_dir(log.root) / "paused.json", limit=_marker_limit(log.root))[
        0
    ]
    if not isinstance(marker, dict) or type(marker.get("paused")) is not bool:
        return None
    before = marker.get("mark")
    if not _pause_prefix_matches(log, before, marker.get("proof")):
        return None
    if not _prefix_is_forward(log, before):
        return None
    current_marks = _read_shard_mark(log)
    if current_marks is None:
        return None
    local = {
        "paused": marker["paused"],
        "current_mark": before,
        "transition": marker.get("transition"),
    }
    if before != current_marks:
        try:
            paused = _pause_with_transition(log, local, _newer_pause_flag)
        except ValueError:
            return None
    else:
        paused = marker["paused"]
    local["current_mark"] = current_marks
    transition = local.get("transition")
    if (
        not isinstance(transition, dict)
        or type(transition.get("paused")) is not bool
        or transition["paused"] != paused
    ):
        # A legacy or restored resume cannot authorize work without its winning flag.
        # The caller's bounded cold rebuild resolves it from the authoritative log.
        return None
    if transition.get("absent") is True:
        if paused:
            return None
    elif _saved_transition(transition) in (None, ()):
        return None
    if paused is None:
        return None
    if checkpoint is not None:
        checkpoint.update(
            paused=paused,
            mark=before,
            proof=marker["proof"],
            current_mark=current_marks,
            transition=transition,
        )
    return paused


def _quarantine_stale_done(log, tools, fingerprint: str) -> bool:
    """Remove only a matching derived done file after authoritative absence is proven."""
    repo = log.root
    _pending, done = tools["tick_paths"](repo, fingerprint)
    if not done.exists():
        return True
    document, document_fingerprint = _pending_document(done, limit=_marker_limit(log.root))
    if document is None or not _append_only_forward(document.get("mark"), log):
        return False
    locator = document.get("audit")
    if not isinstance(locator, dict) or not {"id", "shard", "offset", "bytes", "digest"} <= set(
        locator
    ):
        return False
    if not isinstance(locator.get("id"), str) or not locator.get("id"):
        return False
    if type(locator.get("offset")) is not int or locator["offset"] < 0:
        return False
    if type(locator.get("bytes")) is not int or not 0 < locator["bytes"] <= _audit_limit(log):
        return False
    recorded = document.get("fingerprint")
    return (recorded is None or recorded == fingerprint) and tools.get(
        "delete_done_if_same", tools["delete_if_same"]
    )(done, document_fingerprint)


def _read_audit_window(log, window: tuple[Path, int, int, int], reader=None) -> bytes | None:
    """Read one validated window, with the preceding newline when it has one."""
    path, offset, size, file_size = window
    if reader is None:
        reader = read_range_nofollow
    try:
        if offset:
            data, actual = reader(path, offset - 1, size + 1)
            if actual != file_size or not data.startswith(b"\n"):
                return None
            data = data[1:]
        else:
            data, actual = reader(path, 0, size)
        if actual != file_size or len(data) < size:
            return None
    except OSError:
        return None
    return data[:size]


def _publish_rebuild(log, events, marks, proof, audits, tools, expected_fingerprint=None) -> bool:
    """Reconcile exact derived artifacts only after locked proof revalidation."""
    if log.skipped_lines:
        raise ValueError("cold rebuild cannot publish an incomplete parsed log")
    if expected_fingerprint is not None and expected_fingerprint not in audits:
        if not _quarantine_stale_done(log, tools, expected_fingerprint):
            raise ValueError("stale done marker could not be quarantined")
    repo = log.root
    selected = (
        audits.items()
        if expected_fingerprint is None
        else ((expected_fingerprint, audits.get(expected_fingerprint)),)
    )
    for fingerprint, audit in selected:
        if audit is None:
            continue
        _pending, done = tools["tick_paths"](repo, fingerprint)
        existing = _pending_document(done, limit=_marker_limit(repo))[0]
        stream = {"fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}"}
        material = existing if isinstance(existing, dict) else {}
        reservation_digest, matches = tools["reservation_for_completion"](
            material, stream, _pending
        )
        if not matches:
            continue
        FS.atomic_write(
            done,
            _encode_marker(
                log,
                {
                    **stream,
                    "audit": audit,
                    "mark": marks,
                    "reservation_digest": reservation_digest,
                },
            ),
        )
        if _pending.exists():
            tools["delete_if_same"](_pending, reservation_digest)
    paused = ACT.is_paused(events)
    tools["write_pause"](
        repo,
        log,
        paused,
        "migrated",
        mark=marks,
        checkpoint={"mark": marks, "proof": proof},
        transition=_pause_transition(events),
    )
    FS.atomic_write(
        _index_dir(repo) / "ready.json",
        _encode_marker(log, {"schema": "dispatch-index@1", "covered": len(events)}),
    )
    return paused


def _rebuild_marker_index(log, tools, expected_fingerprint: str | None = None) -> bool | None:
    """Compute cold markers outside the lock; None means revalidation was unavailable."""
    published = False
    for _ in range(2):
        before = _shard_mark(log)
        events, marks, digests = log.read_verified(snapshot=False)
        audits = tools["audit_locations"](log)
        tokens = _pause_file_tokens(log, marks)
        proof = tools["pause_proof"](log, marks)
        # Bind both observations to the exact bytes parsed above before taking the lock.
        if tokens is None or not isinstance(proof, dict) or proof.get("digests") != digests:
            continue
        if not audits or expected_fingerprint is not None:
            with log.transaction():
                if tokens != _pause_file_tokens(log, marks):
                    continue
                if before != _shard_mark(log):
                    continue
                return _publish_rebuild(
                    log, events, marks, proof, audits, tools, expected_fingerprint
                )
        # Historical artifacts retain their own reservations and audits, but append
        # lock tenure is bounded per fingerprint rather than the entire history.
        for fingerprint, audit in audits.items():
            with log.transaction():
                if tokens != _pause_file_tokens(log, marks):
                    break
                if before != _shard_mark(log):
                    break
                selected = {fingerprint: audit}
                _publish_rebuild(log, events, marks, proof, selected, tools, expected_fingerprint)
                published = True
    # A completed publication is valid at its captured prefix even if a later append
    # prevents another marker's publication. No verified publication means unavailable.
    return ACT.is_paused(events) if published else None
