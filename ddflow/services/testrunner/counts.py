"""A runner's own verdict counts (`3 failed, 112 passed`), read out of its summary line; and how many tests a run collected and how many it counted, read from pytest's own output.

An xdist worker that breaks on its last test ends the run with exit 0 and a test missing
(B748641defa). pytest says so all the same: with a line that starts INTERNALERROR>, and with a
progress that stops below 100% (rounded down: one test lost of 42000 reads 99%). The tests of
another runner are not counted: its exit code decides, and the record says so.
"""

from __future__ import annotations

import re
from typing import Any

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


#: At the start of a line, or right behind the results printed so far.
_CRASH = re.compile(r"^[.FEsxXpPrRuU,-]*INTERNALERROR>", re.M)
#: The progress at the end of a line of results: `..s.  [ 83%]`, `a.py::t PASSED [4/6]`; after a
#: crash it stands alone, still at the right.
_PROGRESS = re.compile(
    r"(?:(?:^|\s|[.FEsxXpPrRuU,-])"
    r"(?:[.FEsxXpPrRuU,-]+|PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)(?: \(.*\))?|^)"
    r"\s+\[ *(\d+)(?:%|/(\d+))\]"
)
_ALL = 100  # per cent
_SUMMARY = re.compile(
    r"^(?:=+ )?(\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed|warnings?)\b.*)"
)
_TIMED = re.compile(r" in \d[\d.]*s\b")  # pytest always ends it so


def tally(output: str) -> dict[str, Any]:
    """``counted`` (tests with a result) and ``collected`` of the pytest runs in ``output``, added
    up; ``counted_percent`` in place of ``collected`` when one stopped below 100% and its progress
    gives no number; ``internal_error``. {} when no pytest run is seen."""
    runs = _Runs()
    for line in output.splitlines():
        if m := _PROGRESS.search(line):
            runs.progress(int(m[1]), int(m[2] or 0))
        elif (m := _SUMMARY.match(line)) and _TIMED.search(line):
            counts = counts_of(m[1])
            counts.pop("deselected", None)
            runs.summary(sum(counts.values()))
    runs.cut_off()
    out: dict[str, Any] = {"counted": runs.counted} if runs.seen else {}
    if runs.percent < _ALL:
        out["counted_percent"] = runs.percent
    elif runs.seen and runs.known:
        out["collected"] = runs.collected
    if _CRASH.search(output):
        out["internal_error"] = True
    return out


class _Runs:
    """The pytest runs of one output, added up as their lines go by."""

    def __init__(self) -> None:
        self.counted, self.collected, self.percent = 0, 0, _ALL
        self.seen, self.known = False, True
        self._at: tuple[int, int] | None = None  # of the run being read: (reached, of or 0)

    def progress(self, reached: int, of: int) -> None:
        """Within one run it never goes back: when it does, that run is over without a summary."""
        if self._at and (of != self._at[1] or reached < self._at[0]):
            self.cut_off()
        self._at = (reached, of)

    def summary(self, n: int) -> None:
        self.seen, self.counted = True, self.counted + n
        if self._at is None:
            self.known = False
        elif self._at[1]:
            self.collected += self._at[1]
        elif self._at[0] < _ALL:
            self.percent = min(self.percent, self._at[0])
        else:
            self.collected += n
        self._at = None

    def cut_off(self) -> None:
        """The run being read ends without a summary (cut off, or `-qq` switches it off)."""
        if self._at and self._at[1]:
            self.seen = True
            self.counted, self.collected = self.counted + self._at[0], self.collected + self._at[1]
        elif self._at:
            self.percent = min(self.percent, self._at[0])
        self._at = None


def lost(numbers: dict[str, Any]) -> str:
    """Why a run with these `tally` numbers is no pass, "" when nothing says so."""
    said = []
    if numbers.get("internal_error"):
        said.append("the test runner reported an internal error")
    counted = numbers.get("counted", 0)
    if (percent := numbers.get("counted_percent", _ALL)) < _ALL:
        said.append(f"it counted {counted or 'some'} tests, {percent}% of those it collected")
    elif counted < numbers.get("collected", 0):
        said.append(f"it counted {counted} of {numbers['collected']} tests it collected")
    if not said:
        return ""
    return f"{' and '.join(said)}: tests are missing, so this run is no pass whatever its exit code"


#: What a display plugin prints in place of pytest's own results, its name, and how to leave it out.
_DISPLAYS = ((re.compile(r"^Results \([\d.]+s\):", re.M), "pytest-sugar", "-p no:sugar"),)


#: pytest that was asked which tests there are: `1 test collected in 0.01s`, under `-qq` `a.py: 1`.
_ONLY_ASKED = re.compile(r"\btests? collected\b.* in \d|^no tests collected\b|^.+\.py: \d+$", re.M)


def judge(output: str, runner: str, *, probe: bool = False) -> tuple[dict[str, Any], str]:
    """(the `tally` numbers of ``output``, why its run is no pass or ""). ``runner``: "pytest" when
    the command is known to run it, "other" for tests some other runner ran, "" for a command that
    need not run any. What pytest itself says of missing tests counts whatever started it (`make`).
    Tests that were not counted are said so: `not_counted`. A ``probe`` may only ask pytest which
    tests there are: that claims none ran."""
    numbers = tally(output)
    if why := lost(numbers):
        return numbers, why
    if not runner or "counted" in numbers or (probe and _ONLY_ASKED.search(output)):
        return numbers, ""
    numbers = {"not_counted": True}
    if runner != "pytest" or _PROGRESS.search(output):
        return numbers, ""
    for shows, plugin, off in _DISPLAYS:
        if shows.search(output):
            what = f"{plugin} replaces its display: add `{off}` to the test command"
            break
    else:
        what = (
            "a plugin that replaces its display, or a redirect, hides them: let the test command "
            "print pytest's own summary"
        )
    return numbers, f"the output holds no result of pytest, so its tests cannot be counted; {what}"
