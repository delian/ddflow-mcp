"""The `[lane_io]` section: the durable input and output log of each launched lane (RS-lane-io-log).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


def _bool(v: object) -> str:
    return "" if isinstance(v, bool) else "must be true or false"


@declare("lane_io")
@dataclass
class LaneIoConfig:
    """What a lane launched by ddflow said and was told, kept in its work directory."""

    enabled: bool = knob(
        True,
        doc="Whether a lane that ddflow launches itself (the headless driver) keeps an append-only, redacted log of the prompt it was given, each line of its output and error stream, and its exit, under its durable work directory (`.ddflow/local/work/<lane>/io.jsonl`). A restored or taking-over agent reads it with `ddflow lanes log <lane>`. Off writes nothing. Harness subagents that ddflow does not launch are not covered: their transcripts are the transcript reader's.",
        check=_bool,
    )
    max_bytes: int = knob(
        4_194_304,
        doc="Bytes at which a lane's active log file is closed and a new one started (rotation). With `max_segments` it bounds one lane's log to about `max_bytes * max_segments`. 0 refuses to keep a log.",
        check=int_at_least(0),
    )
    max_segments: int = knob(
        4,
        doc="Files one lane's log keeps (the active one and the rotated ones). Past it the oldest is deleted and a visible `truncated` marker frame records how many frames went; the hash chain goes on across the cut.",
        check=int_at_least(1),
    )
    max_frame_chars: int = knob(
        8192,
        doc="Longest text one frame holds. A longer line is cut and the frame says so (`cut`).",
        check=int_at_least(64),
    )
    retention_days: int = knob(
        30,
        doc="Days a lane's log is kept after its last frame: when a lane starts, the log files of other lanes older than this are deleted. 0 keeps them until the work directory is removed.",
        check=int_at_least(0),
    )
    read_max_bytes: int = knob(
        8_388_608,
        doc="Most bytes of one log file a read looks at: `ddflow lanes log` reads a file's tail up to it, and `--verify` stops at a file bigger than it and says so.",
        check=int_at_least(1024),
    )
    anchor_interval_s: int = knob(
        900,
        doc="Seconds between the notes (`session.note`, source `lane-io-anchor`) that record the head of a running lane's log (its last sequence number and hash) in the committed event log, written while frames arrive, so a log whose tail was cut off after a crash or restart is caught by `ddflow lanes log --check`. One more is written when the lane ends. 0 writes only the one at the end. Each note is an event in the committed log: a long interval writes fewer.",
        check=int_at_least(0),
    )
    tail: int = knob(
        40,
        doc="Frames `ddflow lanes log <lane>` shows when no `--tail` is given.",
        check=int_at_least(1),
    )
    max_tokens: int = knob(
        1500,
        doc="Most tokens (an estimate) `ddflow lanes log` renders for one answer; older frames are left out and counted. The raw file stays on disk for a grep.",
        check=int_at_least(100),
    )
