"""The `[delta]` section: what `ddflow delta` reports and how much of it (AE-delta-report).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("delta")
@dataclass
class DeltaConfig:
    """`ddflow delta`: the window, the sections and the size of the text."""

    since: str = knob(
        "24h",
        doc="The window `ddflow delta` reads when no --since is given: a duration back from now (90m, 24h, 7d) or a date or time (2026-12-14, 2026-12-14T09:00Z).",
    )
    sections: str = knob(
        "",
        doc="Which sections `ddflow delta` reports and in what order, comma separated: approvals, digest, main, lanes, recovery, jobs, progress, bugs, changes, cost. Empty means all of them in that order. An unknown name is reported as an unavailable section, never dropped.",
    )
    rows: int = knob(
        5,
        doc="How many detail lines each section of the text prints before '+N more' (see data_rows for the data). 0 prints the headline of each section only.",
        check=int_at_least(0),
    )
    coordinator_since: str = knob(
        "1h",
        doc="The window `ddflow coordinator-report` reads when no --since is given: a duration back from now (1h, 90m, 24h) or a date or time.",
    )
    coordinator_lines: int = knob(
        60,
        doc="The most lines of text `ddflow coordinator-report` prints when no --lines is given; parts shrink their rows before any line is cut, and the last line (what could not be read) is always kept.",
        check=int_at_least(1),
    )
    data_rows: int = knob(
        10,
        doc="How many rows of each list the data of `ddflow delta` carries (--json and MCP), the rest counted in `<key>_more`; lists are ordered by importance. 0 lifts the cut, as --full does (unless [output].allow_full is false).",
        check=int_at_least(0),
    )
