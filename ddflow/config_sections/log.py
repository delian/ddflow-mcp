"""The `[log]` section: its dataclass, the values it accepts and its knob docs.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("log")
@dataclass
class LogConfig:
    """Reading the append-only log — the cost every state-reading call pays."""

    reuse_parsed: bool = knob(
        True,
        doc="Re-use already-parsed events instead of re-parsing the whole log on every read. Sound because the log is APPEND-ONLY: a line that has been parsed can never change, so only the appended tail is new. Measured at 20k events: JSON parsing is 97ms of a 115ms read (84%), so this is where the time is. Set false to always re-read from scratch — slower, and the only reason to want it is a shard being rewritten in place under a running process, which `ddflow doctor` reports as a content-address mismatch anyway. It also turns off the per-shard append facts in `.ddflow/local/shardmeta/`, so a fresh process's append parses every shard.",
    )
    max_cached_events: int = knob(
        200_000,
        doc="Memory ceiling for reuse_parsed, in events, across every log the process has read. Measured over a full load: ~2.5 KB per parsed event on a real project log (339 MB traced, ~380 MB of RSS for 137,407 events) and ~1.5 KB on a synthetic one, so the 200,000 default holds about 300 to 500 MB in a long-lived MCP server, depending on how much gate evidence the events carry. Above the ceiling the cache is not used and reads cost what they always did — graceful, not a failure. A project big enough to hit this wants an on-disk state snapshot rather than a bigger process.",
    )
    lock_wait_notice_s: int = knob(
        5,
        doc="A command that has waited this many seconds for the events append lock says so once on stderr, naming the holder (pid and command) and how long it will keep waiting, instead of pausing silently: on a loaded host a write can queue behind other lanes for minutes. 0 stays silent. The wait itself is bounded by `[lease] acquire_timeout_s`.",
        check=int_at_least(0),
    )
    redact_builtin_shapes: bool = knob(
        True,
        doc="Also apply ddflow's built-in credential shapes (`core/secret_shapes.py`: Google/Gemini, Anthropic, OpenAI, xAI, Groq, GitHub, AWS, Slack, Stripe, Hugging Face, npm keys and a `key = <long value>` assignment) to every text written to the committed log, whatever `[session] redact_patterns` says. Setting redact_patterns replaces its own defaults, so without this a project that tunes the list loses these; turn this off only if the shapes mask text you must keep byte for byte.",
    )
    #: Commit ddflow's own event shards after complete and release (Bcd3512c891).
    commit_events: bool = knob(
        True,
        doc="At the doors named by `commit_events_at` (merge, complete, release, stop), commit the event shards (`.ddflow/events/*.jsonl`, nothing else) in the primary checkout, so a clone or a pull always gets the whole log. Hooks run as usual; a refusal never fails the operation and `ddflow doctor` lists shards left uncommitted. Nothing is pushed. false leaves committing the log to you.",
    )
    commit_events_at: list[str] = knob(
        factory=lambda: ["merge", "complete", "release", "stop"],
        doc="The doors at which ddflow commits the event shards (needs commit_events): merge (after an item lands), complete, release, stop (a session ends). Drop one to leave that door's shards to the next.",
        check=lambda v: "; ".join(
            f"{d!r} is not a door (merge, complete, release, stop)"
            for d in v
            if d not in ("merge", "complete", "release", "stop")
        ),
    )
    commit_events_message: str = knob(
        "events: {reason}",
        doc="The commit message of an event-log commit; `{reason}` is the door and item, e.g. `complete T1`. Keep it short.",
    )
    commit_events_scope: str = knob(
        "own",
        doc="Whose shards an event-log commit at a door takes: `own` (the committing lane's own shard; blobs it names land first in a separate lane-neutral commit, so reverting the shard commit drops no evidence) or `all` (every dirty shard and its blobs together, the older behaviour). A shard `own` leaves is not lost: it stays on disk, listed by `doctor`, and its lane's next door commits it.",
        check=lambda v: "" if v in ("own", "all") else f"{v!r} is not a scope (own, all)",
    )
    checkpoint_push: bool = knob(
        False,
        doc="Let `ddflow checkpoint --push` push the checkpoint commit. Off by default: pushing is the operator's word, so with it off the verb only commits the event shards and says it did not push. On, the push goes to `checkpoint_remote` and never to the project's default branch unless `checkpoint_push_main` is on too. Never forced.",
    )
    checkpoint_push_main: bool = knob(
        False,
        doc="Let `ddflow checkpoint --push` push when the checked-out branch is the project's default branch (needs `checkpoint_push`). Off by default: nothing goes to main without the operator's explicit word.",
    )
    checkpoint_remote: str = knob(
        "origin",
        doc="The remote `ddflow checkpoint --push` pushes to (needs `checkpoint_push`).",
    )
    pre_push_events: str = knob(
        "warn",
        choices=("warn", "block", "off"),
        strictest=("block", "a push never leaves event shards out"),
        doc="What scripts/ci/pre-push does when event shards in the primary checkout are not committed, so the push leaves them out: `warn` (default) names them, `block` refuses the push, `off` says nothing.",
    )
    #: The on-disk read snapshot (B166) as knobs (B-log-snapshot-knobs).
    snapshot: bool = knob(
        False,
        doc="Off by default since a measurement: on a real 137,407-event log a cold load takes 3.4 s with the snapshot and 2.6 s without (14.7 s against 12.6 s at 1M synthetic events), the load peaks ~200 MB higher, and each fingerprint costs ~113 MB of disk. Turning it off also deletes snapshot files an earlier setting left. It does not touch the per-shard append facts in `.ddflow/local/shardmeta/`, which follow `reuse_parsed` and the environment switch below. Keep an on-disk read snapshot of the parsed log in `.ddflow/local/` so a cold one-shot command does not re-parse the whole log. It is a cache: every doubt ends in parsing the log, and the log stays the only source of truth. Needs `reuse_parsed`. `false` neither reads nor writes it; the environment variable `DDFLOW_SNAPSHOT=0` also turns it and the shard facts off for one process and wins over this setting.",
    )
    snapshot_min_events: int = knob(
        5000,
        doc="No snapshot is written below this many events: a cold parse is cheap there and a file is not free. Lower it to snapshot a small log (tests do), raise it to snapshot only a large one. 0 removes this threshold only: a snapshot is still rewritten just when at least 1000 events (or a tenth of what it already covers) have been added.",
        check=int_at_least(0),
    )
    snapshot_max_mb: int = knob(
        256,
        doc="Size cap for the read snapshot, in megabytes: a snapshot that would exceed it is not kept, and when the snapshots of all versions together exceed it the oldest of the others are collected. 0 keeps none.",
        check=int_at_least(0),
    )
    snapshot_stale_days: int = knob(
        7,
        doc="Days a snapshot written by OTHER code (another ddflow version or parser) is kept before the next write collects it. One snapshot exists per version and parser, so worktrees on different versions do not overwrite each other's; this bounds how long an abandoned one stays.",
        check=int_at_least(1),
    )
    snapshot_touch_s: int = knob(
        86400,
        doc="A snapshot in use is marked as used (its modification time refreshed) at most this often, in seconds, so a long-lived reader's snapshot is not collected as abandoned by a sibling checkout on other code. 0 refreshes it on every read.",
        check=int_at_least(0),
    )

    evidence_blobs: bool = knob(
        False,
        doc="Keep large gate evidence (a reviewer's findings, a command's output tail) out of the event shards: the value is stored once under `.ddflow/blobs/` by its sha256 and the event keeps a small reference, so the log you read, commit and clone stays small (gate evidence was half the bytes of a real log). Readers that show or reuse the evidence read the blob back; one that is missing or altered is reported as unavailable, never as empty, and `ddflow doctor` names it. Blobs are committed with the shards. Off by default: the first write records the `evidence-blobs` capability, after which a ddflow without it is refused every gate event on this log (and a patch-skewed one every write), so turn it on once every checkout that writes this log runs this release (`ddflow upgrade`). Existing references keep resolving when it is off, and `false` writes evidence inline, as before.",
    )
    evidence_blob_keys: list[str] = knob(
        factory=lambda: ["chunk_findings", "tail", "selected_tests"],
        doc="The evidence keys that may move out of line (needs evidence_blobs): by default the reviewer findings, the command output tail and the selected-tests list, which were 60% of gate evidence. A key a reader compares as plain text should not be added: a reader that has not been taught to read blobs back sees a reference where it expects the value.",
    )
    evidence_blob_min_bytes: int = knob(
        256,
        doc="A value under an evidence key goes out of line only when its JSON is at least this many bytes: a small value is cheaper in the shard than as a file. The default was 1024 before PS-evidence-inline; 256 keeps mid-sized findings and tails out of the shard too (PS-evidence-inline). It applies to NEW gate events only, and only once `evidence_blobs` is on: events already written are never rewritten and keep resolving. Set 1024 to restore the old threshold. 0 turns moving values out off.",
        check=int_at_least(0),
    )
