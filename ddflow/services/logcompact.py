"""One-time, reversible compaction of old `lease.renewed` runs (B7db9dbf0f6).

A run is consecutive events of ONE subject that are plain renewals (`at`, `holder` only) of the
same holder with a non-decreasing `at`, all older than a cutoff. The fold takes only the newest
renewal of a lease (`renewed_at` moves forward only, and a contest window widens to the newest
`at`), and no other event of the subject sits between the run's members, so every member but the
last is subsumed by it: the compacted log folds to the same lease state (`lease`,
`lease_contest`, `displaced`), which `apply` re-checks before it writes anything.

The last member becomes the SUMMARY: the same event (agent, lamport, ts) whose data gains
`compacted: {count, first_at, archive, sha256}`; its id is recomputed so `verify` still holds. The
dropped lines and the summary's original line go to `.ddflow/archive/lease-renewed-<stamp>.jsonl`,
which is committed, and `restore` puts every shard back byte for byte. Nothing else changes.

Writers and readers: `apply` and `restore` hold the append lock, and rewrite each shard
atomically. A clone that had seen a shard before reports it under "Lost events" until
`ddflow doctor --accept-lost-events`; this is the cost of any rewrite of a committed log.

Ports and adapters: no new port. It reuses `adapters.clock` (the clock), `adapters.digest`, the
`infra.fsio` atomic write and `infra.log.EventLog` (its shards and append lock); the planner
(`plan`, `lease_state`) is pure, the IO is `apply` and `restore` only.

Run: `python -m ddflow.services.logcompact [--root DIR] plan|apply --yes|restore ARCHIVE`.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.digest import content_digest
from ..config import Config
from ..core.events import Event
from ..core.model import fold
from ..infra import fsio
from ..infra.log import EventLog

ARCHIVE_DIR = ".ddflow/archive"
ARCHIVE_PREFIX = "lease-renewed-"
DEFAULT_OLDER_THAN_S = 7 * 86400
MIN_RUN = 2  # a run of one has nothing to fold into
_PLAIN_KEYS = {"at", "holder", "schema"}


@dataclass
class Plan:
    drop: set[str] = field(default_factory=set)  # event ids removed
    summarize: dict[str, int] = field(default_factory=dict)  # kept-last id -> dropped count
    first_at: dict[str, float] = field(default_factory=dict)  # kept-last id -> first run `at`
    events: int = 0
    renewals: int = 0

    @property
    def dropped(self) -> int:
        return len(self.drop)


#: The first and last second `datetime` can name; a cutoff beyond them is clamped (the text
#: compares as "every event" or "no event" all the same).
_EPOCH_MIN, _EPOCH_MAX = -62135596800.0, 253402300799.0


def _iso_cutoff(now: float, older_than_s: float) -> str:
    at = min(max(now - older_than_s, _EPOCH_MIN), _EPOCH_MAX)
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%S")


def _eligible(ev: Event, cutoff: str) -> bool:
    return (
        ev.kind == "lease.renewed"
        and "at" in ev.data
        and "holder" in ev.data
        and set(ev.data) <= _PLAIN_KEYS
        and ev.ts < cutoff
    )


def plan(events: list[Event], cutoff: str) -> Plan:
    """The compaction of ``events`` (Lamport-sorted, as `EventLog.read_all` returns them)."""
    out = Plan(events=len(events))
    by_subject: dict[str, list[Event]] = defaultdict(list)
    for ev in events:
        by_subject[ev.subject].append(ev)
        out.renewals += ev.kind == "lease.renewed"
    for seq in by_subject.values():
        run: list[Event] = []
        for ev in [*seq, None]:  # None: a sentinel that closes the last run
            if ev is not None and _eligible(ev, cutoff):
                if run and (
                    ev.data["holder"] != run[-1].data["holder"]
                    or float(ev.data["at"]) < float(run[-1].data["at"])
                ):
                    _close(run, out)
                    run = []
                run.append(ev)
                continue
            _close(run, out)
            run = []
    return out


def _close(run: list[Event], out: Plan) -> None:
    if len(run) < MIN_RUN:
        return
    last = run[-1]
    out.drop.update(e.id or e.compute_id() for e in run[:-1])
    out.summarize[last.id or last.compute_id()] = len(run) - 1
    out.first_at[last.id or last.compute_id()] = float(run[0].data["at"])


def lease_state(events: list[Event]) -> dict[str, str]:
    """What the compaction must preserve: every item's lease, its contest and displaced claims."""
    items = fold(events, strict=False).items
    return {k: repr((it.lease, it.lease_contest, it.displaced)) for k, it in items.items()}


def _digest(raws: list[str]) -> str:
    return content_digest("\n".join(raws))


def _id_of(raw: str) -> str:
    """The event id of a shard line: its `id`, or the computed one for a line written without it
    (the reader treats both as one identity); "" for a line that is not an event."""
    try:
        got = json.loads(raw).get("id")
        return got if isinstance(got, str) and got else Event.from_json(raw).compute_id()
    except (ValueError, TypeError, AttributeError, KeyError):
        return ""


def _encode(lines: list[str]) -> str:
    """A shard's text: one line each, newline-terminated; no lines is an empty file."""
    return "\n".join(lines) + "\n" if lines else ""


def _shard_lines(log: EventLog) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for shard in log.shards():
        try:
            text = shard.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:  # a write torn inside a multi-byte character
            raise RuntimeError(f"{shard.name} is not valid UTF-8 ({exc}); repair it first") from exc
        if text and not text.endswith("\n"):
            raise RuntimeError(f"{shard.name} ends in a torn line; repair it before compacting")
        out[shard.name] = text.split("\n")[:-1] if text else []  # not splitlines(): U+2028 is data
    return out


def summary_of(ev: Event, count: int, first_at: float, archive: str, sha: str) -> Event:
    data = {
        **ev.data,
        "compacted": {"count": count, "first_at": first_at, "archive": archive, "sha256": sha},
    }
    new = Event(ev.kind, ev.subject, data, ev.agent, ev.lamport, ev.ts, "", ev.schema)
    return Event(**{**new.__dict__, "id": new.compute_id()})


def report(
    log: EventLog,
    *,
    older_than_s: float = DEFAULT_OLDER_THAN_S,
    verify: bool = True,
    now: float | None = None,
) -> dict[str, Any]:
    """The dry run: what `apply` would do, and (with ``verify``) proof that the lease state of
    the compacted log equals the original's. Writes nothing."""
    events = log.read_all()
    p = plan(events, _iso_cutoff(CLOCK.wall() if now is None else now, older_than_s))
    out: dict[str, Any] = {
        "events": p.events,
        "renewals": p.renewals,
        "dropped": p.dropped,
        "summaries": len(p.summarize),
        "events_after": p.events - p.dropped,
        "older_than_s": older_than_s,
    }
    if verify:
        lines = _shard_lines(log)
        _, rewritten = _rewrites(lines, events, p, "")
        out["lease_state_equal"] = _compacted_state(lines, rewritten) == lease_state(events)
    return out


def _compacted_state(
    before: dict[str, list[str]], rewritten: dict[str, list[str]]
) -> dict[str, str]:
    """The exact rewritten text, with reader-compatible event-id de-duplication."""
    events: dict[str, Event] = {}
    for lines in {**before, **rewritten}.values():
        for raw in lines:
            try:
                event = Event.from_json(raw)
                events[event.id or event.compute_id()] = event
            except (ValueError, TypeError, AttributeError, KeyError):
                continue  # opaque, non-event lines are retained as data, as the reader does
    unique = sorted(events.values(), key=lambda e: (e.lamport, e.agent, e.id or e.compute_id()))
    return lease_state(unique)


def _rewrites(
    lines: dict[str, list[str]], events: list[Event], p: Plan, rel: str
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """The archive entries and, per changed shard, its new lines: dropped lines leave, each run's
    last renewal becomes its summary."""
    by_id = {e.id or e.compute_id(): e for e in events}
    entries: list[dict[str, Any]] = []
    rewritten: dict[str, list[str]] = {}
    raws_of_summary: dict[str, list[str]] = defaultdict(list)
    runs = _runs_of(events, p)  # each dropped id -> the summary of its run
    for name, shard_lines in lines.items():
        for i, raw in enumerate(shard_lines):
            rid = _id_of(raw)
            if rid in p.drop:
                entries.append({"shard": name, "line": i, "raw": raw, "id": rid})
                raws_of_summary[runs[rid]].append(raw)
    for name, shard_lines in lines.items():
        keep: list[str] = []
        changed = False
        for i, raw in enumerate(shard_lines):
            rid = _id_of(raw)
            if rid in p.drop:
                changed = True
                continue
            if rid in p.summarize:
                changed = True
                sha = _digest(raws_of_summary[rid])
                new = summary_of(by_id[rid], p.summarize[rid], p.first_at[rid], rel, sha)
                entries.append(
                    {"shard": name, "line": i, "raw": raw, "id": rid, "summary_id": new.id}
                )
                keep.append(new.to_json())
            else:
                keep.append(raw)
        if changed:
            rewritten[name] = keep
    return entries, rewritten


def apply(
    log: EventLog, *, older_than_s: float = DEFAULT_OLDER_THAN_S, now: float | None = None
) -> dict[str, Any]:
    """Plan outside the append lock. Inside it check for concurrent changes, read current
    shards, and fold the exact replacement text BEFORE any archive or shard write."""
    now = CLOCK.wall() if now is None else now
    mark = log.mark(clock=False)
    events = log.read_all()
    p = plan(events, _iso_cutoff(now, older_than_s))
    if not p.drop:
        return {"dropped": 0, "archive": ""}
    with log.transaction():
        if log.mark(clock=False) != mark:
            raise RuntimeError("the log changed while the compaction was planned; run it again")
        lines = _shard_lines(log)
        stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%dT%H%M%SZ")
        rel = f"{ARCHIVE_DIR}/{ARCHIVE_PREFIX}{stamp}.jsonl"
        n = 1
        while (log.root / rel).exists():  # never replace an earlier compaction's only copy
            n += 1
            rel = f"{ARCHIVE_DIR}/{ARCHIVE_PREFIX}{stamp}-{n}.jsonl"
        entries, rewritten = _rewrites(lines, events, p, rel)
        if {e["id"] for e in entries} != set(p.drop) | set(p.summarize):
            # a planned line is gone: an interleaved change that kept the log's size
            raise RuntimeError("the log changed while the compaction was planned; run it again")
        if _compacted_state(lines, rewritten) != lease_state(events):
            raise RuntimeError("rewritten shards would change lease state; nothing was written")
        header = {
            "kind": "compaction.archive",
            "version": 1,
            "created": stamp,
            "seq": _next_seq(log.root / ARCHIVE_DIR),
            "older_than_s": older_than_s,
            "entries": len(entries),  # `restore` refuses an archive cut short of these
            "lines_before": {n: len(v) for n, v in lines.items() if n in rewritten},
            # what each rewritten shard holds afterwards: `restore` refuses a shard that no
            # longer starts with it (a later compaction must be restored first)
            "after": {
                n: {"lines": len(v), "sha": content_digest(_encode(v))}
                for n, v in rewritten.items()
            },
        }
        archive = log.root / rel
        archive.parent.mkdir(parents=True, exist_ok=True)
        body = "\n".join(json.dumps(x, sort_keys=True) for x in [header, *entries]) + "\n"
        fsio.atomic_write(archive, body)  # the archive is durable before any shard changes
        for name, keep in rewritten.items():
            fsio.atomic_write(log.dir / name, _encode(keep))
        dropped = sum(1 for e in entries if "summary_id" not in e)
        return {"dropped": dropped, "summaries": len(entries) - dropped, "archive": rel}


def _runs_of(events: list[Event], p: Plan) -> dict[str, str]:
    """For each dropped id, the id of the summary of its run."""
    out: dict[str, str] = {}
    pending: list[str] = []
    seq_by_subject: dict[str, list[Event]] = defaultdict(list)
    for ev in events:
        seq_by_subject[ev.subject].append(ev)
    for seq in seq_by_subject.values():
        pending = []
        for ev in seq:
            eid = ev.id or ev.compute_id()
            if eid in p.drop:
                pending.append(eid)
            elif eid in p.summarize:
                out.update(dict.fromkeys(pending, eid))
                pending = []
            else:
                pending = []
    return out


def _check_header(header: dict[str, Any]) -> dict[str, Any]:
    """Refuse a header whose shard maps are not shard -> count and shard -> {lines, sha}; returns
    its `lines_before`. Raises RuntimeError (or KeyError/TypeError, which the caller converts)."""
    before = header["lines_before"]
    if not isinstance(before, dict) or not all(isinstance(v, int) for v in before.values()):
        raise RuntimeError("the archive header's lines_before is not a shard -> count map")
    after = header["after"]
    if not isinstance(after, dict) or set(after) != set(before):
        raise RuntimeError("the archive header's after map does not match lines_before")
    if not all(isinstance(v["lines"], int) and isinstance(v["sha"], str) for v in after.values()):
        raise RuntimeError("the archive header's after map is malformed")
    return before


def _check_entries(entries: list[dict[str, Any]], before: dict[str, Any]) -> None:
    """Refuse an entry that does not hash to its id or has no place of its own in a shard the
    header names."""
    seen: set[tuple[str, int]] = set()
    for e in entries:
        if Event.from_json(e["raw"]).compute_id() != e["id"]:
            raise RuntimeError(f"archive line for {e['id']} does not hash to its id; refusing")
        if not isinstance(e["shard"], str) or not isinstance(e["line"], int):
            raise RuntimeError(f"archive entry {e['id']} has a malformed shard or line; refusing")
        at = (e["shard"], e["line"])
        if e["shard"] not in before or not 0 <= e["line"] < before[e["shard"]] or at in seen:
            raise RuntimeError(f"archive entry {e['id']} has no place in its shard; refusing")
        seen.add(at)


def _load_archive(archive: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The header and entries of ``archive``, every entry proven to hash to its id; a refusal
    (RuntimeError) for anything that is not a well-formed compaction archive."""
    try:
        rows = [
            json.loads(x) for x in archive.read_text(encoding="utf-8").splitlines() if x.strip()
        ]
        header, entries = rows[0], rows[1:]
        valid = header.get("kind") == "compaction.archive"
    except (ValueError, IndexError, AttributeError):
        valid = False
    except OSError as exc:
        raise RuntimeError(f"cannot read compaction archive {archive}: {exc}") from exc
    if not valid:
        raise RuntimeError(f"{archive} is not a compaction archive")
    try:
        _check_entries(entries, _check_header(header))
        if header.get("entries", len(entries)) != len(entries):
            raise RuntimeError("the archive holds fewer or more entries than its header records")
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise RuntimeError(f"{archive} is not a well-formed compaction archive: {exc!r}") from exc
    return header, entries


def _rebuild(
    name: str, before: int, mine: dict[int, dict[str, Any]], current: list[str]
) -> tuple[list[str], int]:
    """One shard as it was before the compaction, from its ``current`` lines and the archive's
    entries for it (by original line number); also how many dropped lines came back."""
    cur = iter(current)
    out: list[str] = []
    done = 0
    for i in range(before):
        e = mine.get(i)
        if e is not None and "summary_id" not in e:
            out.append(e["raw"])
            done += 1
            continue
        got = next(cur, None)
        if got is None:
            raise RuntimeError(f"{name} is shorter than the archive expects; refusing")
        if e is not None:  # the summary line goes back to the original event
            if _id_of(got) != e["summary_id"]:
                raise RuntimeError(f"{name} line {i} is not the summary; refusing")
            got = e["raw"]
        out.append(got)
    out.extend(cur)  # appended since the compaction
    return out, done


def _header_seq(path: Path) -> int:
    """The header's recorded sequence, or -1 for a valid legacy archive lacking the field.

    An unreadable or malformed header is not an absent archive: guessing its position could
    overwrite the state of the compaction that produced it. Refuse that uncertainty instead.
    """
    try:
        with path.open(encoding="utf-8") as fh:
            header = json.loads(fh.readline())
        if header.get("kind") != "compaction.archive":
            raise ValueError("header is not a compaction archive")
        _check_header(header)
        if "seq" not in header:
            return -1  # a legacy archive; a present null is malformed
        seq = header["seq"]
        if type(seq) is not int or seq < 0:
            raise ValueError(f"seq {seq!r} is not a non-negative integer")
        return seq
    except (
        RuntimeError,
        OSError,
        ValueError,
        AttributeError,
        TypeError,
        KeyError,
        OverflowError,
    ) as exc:
        raise RuntimeError(f"cannot determine archive sequence from {path.name}: {exc}") from exc


def _next_seq(directory: Path) -> int:
    """One past the highest sequence number any archive here (restored or not) records."""
    seqs = [_header_seq(p) for p in directory.glob(f"{ARCHIVE_PREFIX}*") if p.is_file()]
    return max(seqs, default=0) + 1


def _unrestored_after(archive: Path) -> list[Path]:
    """The archives beside ``archive`` that were made after it and are not restored yet, newest
    first. Order is the recorded sequence number, never the (clock-made) file name; an archive
    valid archive lacking `seq` falls back to timestamp plus numeric suffix; an unreadable header
    is refused rather than silently treated as the oldest archive."""

    def order(p: Path) -> tuple[int, str, int]:
        name = p.name.removesuffix(".jsonl")
        stem, separator, suffix = name.rpartition("-")
        by_name = (stem, int(suffix)) if separator and suffix.isdecimal() else (name, 0)
        return (_header_seq(p), *by_name)

    mine = order(archive)
    later = [p for p in archive.parent.glob(f"{ARCHIVE_PREFIX}*.jsonl") if order(p) > mine]
    return sorted(later, key=order, reverse=True)


def restore(log: EventLog, archive: Path) -> dict[str, Any]:
    """Put every shard back as it was before the compaction that wrote ``archive``.

    Everything is checked and rebuilt in memory first and the shards are written only then, so a
    refusal changes nothing; the archive is renamed `*.restored` afterwards, so a second run
    cannot insert the same lines again."""
    header, entries = _load_archive(archive)
    with log.transaction():
        newer = _unrestored_after(archive)
        if newer:  # a later compaction was made on top of this one: it comes back first
            raise RuntimeError(f"restore {newer[0].name} first (newest archive first); refusing")
        lines = _shard_lines(log)
        rebuilt: dict[str, list[str]] = {}
        done = 0
        for name, before in header["lines_before"].items():
            if name not in lines:  # a shard this log has; never a path the archive names
                raise RuntimeError(f"{name} is not a shard of this log; refusing")
            mine = {e["line"]: e for e in entries if e["shard"] == name}
            present = {_id_of(x) for x in lines[name]}
            if any(e["id"] in present for e in mine.values()):
                continue  # an interrupted `apply` never rewrote this shard: it is original
            want = header.get("after", {}).get(name)
            if want and content_digest(_encode(lines[name][: want["lines"]])) != want["sha"]:
                raise RuntimeError(
                    f"{name} no longer starts as this compaction left it; restore the later "
                    "compactions first (newest archive first); refusing"
                )
            rebuilt[name], n = _rebuild(name, before, mine, lines[name])
            done += n
        for name, out in rebuilt.items():
            fsio.atomic_write(log.dir / name, _encode(out))
        archive.rename(archive.with_name(archive.name + ".restored"))
    return {"restored": done}


def _say(text: str) -> None:
    sys.stdout.write(text + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ddflow.services.logcompact", description=__doc__)
    ap.add_argument("verb", choices=("plan", "apply", "restore"))
    ap.add_argument("archive", nargs="?", help="restore: the archive file")
    ap.add_argument("--root", default=".", help="the repository root")
    ap.add_argument("--older-than-s", type=float, default=DEFAULT_OLDER_THAN_S)
    ap.add_argument("--no-verify", action="store_true", help="plan: skip the lease-state check")
    ap.add_argument("--yes", action="store_true", help="apply/restore: really rewrite the log")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    log = EventLog(root, log_cfg=Config.load(root).log)
    if a.verb == "plan":
        _say(json.dumps(report(log, older_than_s=a.older_than_s, verify=not a.no_verify), indent=2))
        return 0
    if not a.yes:
        sys.stderr.write("refusing: this rewrites the committed log; pass --yes (see plan first)\n")
        return 3
    if a.verb == "restore" and not a.archive:
        ap.error("restore needs the archive file")
    if a.verb == "apply":
        done = apply(log, older_than_s=a.older_than_s)
        _say(json.dumps(done, indent=2))
        return 0 if done["dropped"] else 2  # 2: nothing to do, never collapsed into 0
    else:
        _say(json.dumps(restore(log, Path(a.archive)), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
