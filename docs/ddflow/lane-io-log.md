# The lane io log (RS-lane-io-log)

A restart kills every lane and wipes `/tmp`. What survives is the repository, the git-ignored local
layer and the event log. The lane io log keeps, in the lane's durable work directory
(`ddflow work path <lane>`, `.ddflow/local/work/<lane>/`), what a lane that ddflow launched itself
was told and what it said, so a restored control agent or one that took the lane over
(`ddflow lanes adopt`, [lane-owner.md](lane-owner.md)) reads it instead of replaying raw output.

## What is captured

Only what ddflow launches itself: the headless driver (`process-headless`, and the opencode driver
built on it) and the pty supervisor ([lane-pty.md](lane-pty.md)). Per lane: a `start` frame (pid, program name, scope), the prompt (`in/prompt`), each line
of stdout (`out/stdout`) and stderr (`out/stderr`), and an `exit` frame. Typed terminal input is not
captured by the headless driver (it takes none); the pty supervisor records it only when `[pty_sup] log_input` is on. Harness subagents that ddflow did not launch are covered
by the transcript reader (`services/transcripts.py`), a separate read-only source: this log does not
duplicate them.

## The file

`io.jsonl` is one JSON object per line (a frame); rotated files are `io.1.jsonl` (newest) upward.

    {v, seq, ts, lane, dir, kind, owner, epoch, data, red?, cut?, prev, h}

- `dir`: `in` (sent to the lane), `out` (stdout, stderr), `meta` (start, exit, `marker`, `truncated`).
- `seq` counts from 1 without a gap; `ts` is the wall clock.
- `owner` and `epoch`: the control session that launched the lane and its epoch
  ([lane-owner.md](lane-owner.md)). `ddflow lanes log` marks a frame older than the lane's current
  epoch `FENCED`: its owner was taken over.
- `red`: how many secrets were removed from `data`; `cut`: characters cut from a line longer than a frame.
- `prev` and `h`: the hash of the previous frame and of this one (sha256 of `prev` and the frame without
  `h`, 32 hex digits). An edited, removed or reordered frame breaks the chain at that frame.

## Safety

- Redaction happens before the write: the secret values ddflow injected into the lane (and their JSON
  escaped form), then the session's secret patterns (`[session] redact_patterns`, `redact_extra`, the
  built-in provider shapes). An unfinished line is held until its end, and a line longer than a frame is
  cut with the last 256 characters held back, so a secret split across two reads is whole when redacted.
  A text that cannot be redacted is replaced by a placeholder, never written raw. A split never lands inside
  an injected secret, and a value shorter than four characters is not redacted by value (it would mangle
  ordinary words); the patterns still apply to it.
- Files are 0600, the directory 0700, a symlink is never followed (opening uses O_NOFOLLOW), and the
  log lives under `[work] dir`, never under `/tmp`.
- Everything is bounded: a frame holds at most `max_frame_chars`; a file rotates at `max_bytes`; past
  `max_segments` files the oldest is deleted and a `truncated` frame says how many frames went (the chain
  continues, the oldest kept frame starts it); a read looks at `read_max_bytes` of a file at most;
  `retention_days` deletes the logs of other lanes that long after their last write, when a lane starts;
  the render stays within `max_tokens` and counts what it left out. A log that cannot be kept (a symlink,
  a work directory past `[work] max_bytes`) leaves the lane running; the reason is in the lane's status.
- One writer per lane. A writer that died mid-frame leaves a torn tail: `--check` reports it, and the
  next writer cuts it off and records a `marker` frame (nothing is cut before the log is known to be
  readable). A write error (a full disk) stops the log, not the lane: the reason shows in the lane's status.

## Tamper evidence

The chain detects an edit, a removed frame or a torn tail inside the log. A chain alone cannot see its
own tail cut off, or a stretch spliced out with the hashes recomputed (it is unkeyed), so the head of the
chain (`seq` and `h`) is also recorded in the committed event log, as a `session.note` with source
`lane-io-anchor` (no new event kind): every `[lane_io] anchor_interval_s` seconds while frames arrive
(default 900; 0 = only at the end) and once when the lane ends. `ddflow lanes log --check` compares the log
with every anchor and reports `anchor_ahead` (the log is shorter than anchored: the tail was cut),
`anchor_missing` (a frame inside the kept range that was anchored is gone) and `anchor_mismatch` (its hash
differs). An anchor older than the first kept frame was rotated away, and one made before the oldest frame
on disk belongs to an older log of the same lane name: neither is a problem. A walk that stopped at the read
bound compares no anchors. A lane that crashes between two anchors loses at most the frames since the last
one from this evidence. The note carries the lane, seq, hash and the note's time; it is a pointer, not the
log.

## Use

    ddflow lanes log <lane> [--tail N] [--since SEQ] [--kind K,..] [--text T] [--max-tokens N] [--check]

MCP: `ddflow_lanes view=log lane=...` (an action on the existing tool; no new tool is listed). Exit 2:
the lane has no log. Knobs: `[lane_io] enabled, max_bytes, max_segments, max_frame_chars,
retention_days, read_max_bytes, anchor_interval_s, tail, max_tokens` ([configuration guide](../guide/configuration.md)).

Not done here: copying a harness transcript into the work directory before its 30-day delete (the
transcript reader owns that source; B-am-capture and B-am-ingest are the long-term home). A lane that runs
on a terminal under the pty supervisor ([lane-pty.md](lane-pty.md)) writes this same log (`out/pty` frames).
