"""A runner's own verdict counts (`3 failed, 112 passed`), read out of its summary line."""

from __future__ import annotations

import re

_VERDICT = r"(passed|failed|errors?|skipped|xfailed|xpassed|deselected)"

#: `2 passed, 1 failed in 3.41s` and friends, in the same vocabulary; group 1 is the number,
#: group 2 the verdict.
_COUNT = re.compile(rf"(\d[\d,]*) {_VERDICT}\b")


def last_count_line(out: str) -> str:
    """The last line of ``out`` that counts verdicts (``3 passed``), stripped; "" if none.
    Wider than `summary_lines`: a line need not be a whole banner (jest's
    ``Tests: 3 passed, 3 total`` counts)."""
    for line in reversed(out.splitlines()):
        if _COUNT.search(line):
            return line.strip()
    return ""


def counts_of(summary: str) -> dict[str, int]:
    """``{"passed": 112, "failed": 3}`` from a summary line (plurals folded: ``errors`` ->
    ``error``)."""
    return {
        m.group(2).rstrip("s"): int(m.group(1).replace(",", "")) for m in _COUNT.finditer(summary)
    }
