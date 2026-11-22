"""The `[handoff_pack]` section: the handoff pack a fresh lead session restarts the fleet from.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob

#: The sections of the pack, in the order it prints them (services/handoff_pack.SECTIONS).
PACK_SECTIONS = (
    "queue",
    "fleet",
    "resume",
    "asks",
    "schedules",
    "directives",
    "reports",
    "preferences",
    "machine",
    "risks",
)


def _known_sections(v: object) -> str:
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        return "a list of section names"
    bad = [x for x in v if x not in PACK_SECTIONS]
    return f"unknown section(s) {', '.join(bad)}; one of {', '.join(PACK_SECTIONS)}" if bad else ""


@declare("handoff_pack")
@dataclass
class HandoffPackConfig:
    max_rows: int = knob(
        10,
        doc="Most rows each section of `ddflow handoff` (the handoff pack) prints; the cut says how many more there are. 0 prints every row.",
        check=int_at_least(0),
    )
    note_chars: int = knob(
        300,
        doc="Characters of one agent-written text (a directive, a report, a preference) the handoff pack keeps. 0 keeps none of the text. The text is redacted and fenced as untrusted data.",
        check=int_at_least(0),
    )
    sections: list[str] = knob(
        factory=lambda: list(PACK_SECTIONS),
        doc="The sections the handoff pack holds, from: queue, fleet, resume, asks, schedules, directives, reports, preferences, machine, risks. Drop one to leave it out of the pack and its text.",
        check=_known_sections,
    )
    preference_tag: str = knob(
        "preference",
        doc="The tag that marks a memory as an operator preference (working style). Live memories carrying it are shown in the handoff pack. Empty shows none.",
    )
    record_directives: bool = knob(
        True,
        doc="Whether `ddflow session message` also records the message as a directive note (target, text, time) in the log, so a fresh lead session finds what the previous one told each lane. The inbox itself is local files that a restart may lose. Off keeps messages out of the log.",
    )
    max_directive_bytes: int = knob(
        4000,
        doc="Bytes of one lane launch directive (the prompt a coordinator gave a lane, recorded by `ddflow lanes directive`) kept in the log and printed by `ddflow handoff` RESUME. The text is redacted first; a longer one is cut on a character boundary with a visible marker. 0 keeps none of the text.",
        check=int_at_least(0),
    )
    transcript_fallback: bool = knob(
        True,
        doc="Whether `ddflow handoff` RESUME reads the harness subagent transcripts for a stopped lane that has no recorded directive (the first user record: the prompt the lane was launched with). Read-only, bounded and redacted; off reads nothing.",
    )
    transcript_dir: str = knob(
        "",
        doc="The folder holding the harness sessions to read lane prompts from (each session has a subagents folder with agent-<id>.jsonl files). Empty derives it from the harness descriptors' transcript root plus this repository's path with every non-alphanumeric character as a dash.",
    )
    transcript_scan_max: int = knob(
        300,
        doc="Most subagent transcripts (the newest by modification time) the fallback looks at. The harness deletes old ones; a lane older than the newest N is reported as not found.",
        check=int_at_least(1),
    )
    transcript_first_bytes: int = knob(
        65536,
        doc="Bytes read from the start of each subagent transcript: only its first record (the lane's prompt) is used; a longer record is cut at this bound with a visible marker.",
        check=int_at_least(1),
    )
