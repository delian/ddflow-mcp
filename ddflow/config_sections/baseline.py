"""The `[baseline]` section: the per-sha baseline store (GM-baseline-store) and how the ci and
unit_tests gates read it (GM-baseline-wire).

A new file here is a new section, nothing more registers. The store
(:mod:`ddflow.services.baseline_store`) reads ``keep`` to prune what it remembers. Later
baseline tasks (rerun-alone, known-red registry) add their knobs here too.
"""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob

DEFAULT_COUNT_PATTERNS = (
    "{count} offender",
    "{count} offenders",
    "{count} violation",
    "{count} violations",
    "{count} errors",
    "{count} of {total} failed",
)
MAX_COUNT_PATTERNS = 16
MAX_COUNT_PATTERN_CHARS = 160


def _count_patterns_problem(value: object) -> str:
    if not isinstance(value, list) or len(value) > MAX_COUNT_PATTERNS:
        return f"expected a list of at most {MAX_COUNT_PATTERNS} patterns"
    for pattern in value:
        if (
            not isinstance(pattern, str)
            or len(pattern) > MAX_COUNT_PATTERN_CHARS
            or pattern.splitlines() != [pattern]
            or pattern.count("{count}") != 1
            or pattern.count("{total}") > 1
        ):
            return (
                f"each pattern must be one line up to {MAX_COUNT_PATTERN_CHARS} characters "
                "with exactly one {count} and at most one {total}"
            )
    return ""


@declare("baseline")
@dataclass
class BaselineConfig:
    """What ddflow remembers of how the base branch's tests fail."""

    keep: int = knob(
        14,
        doc="Days the baseline store keeps a measured base sha (`.ddflow/local/baseline-store/`, git-ignored, per project). An entry older than this is pruned the next time the store is written; a base sha not in the store is measured once under the suite lock and stored. 0 keeps nothing: every run measures the base again.",
        check=int_at_least(0),
    )

    source: str = knob(
        "recorded",
        doc="Where the ci and unit_tests gates read the base's known failures from (GM-baseline-wire). 'recorded' (default): the set recorded for the commit the gated tree contains (the fork point of the branch and main for unit_tests, main's tip for ci, which merges it): a failing test in that set with the same failure text is baseline-red and needs no person, a test outside it is a new failure, and a branch behind main is told to merge main once (`ddflow sync`). A sha with no complete record is judged by running the failing tests on it, as before. 'off': always run them on main's current tip, as before this knob. Change it for the project (`ddflow config baseline.source off`), for this machine (add --local), per run (DDFLOW_BASELINE_SOURCE), or over MCP with `ddflow_configure`.",
        choices=("recorded", "off"),
        strictest=(
            "off",
            "no recorded set excuses a failure: the failing tests are run on the tip",
        ),
    )
    measure: str = knob(
        "off",
        doc="Whether a gate that judged a failure on a sha with no complete record starts ONE detached run that records it (GM-baseline-wire): the unit_tests command WHOLE on a scratch checkout of the sha, then each failure alone, a failure that passes alone being recorded flaky, not baseline-red. 'off' (default) never starts one: a gate starts no whole suite nobody asked for. The failing tests themselves are still run alone on the base, so a new failure is told from one the base has, and an existing record is still read. 'auto' switches the full measurement back on: once per sha (a second gate or lane at the same sha sees it running), said on stderr before it starts, and it takes the host suite slot like any suite run. Change it for the project (`ddflow config baseline.measure auto`), for this machine (add --local), per run (DDFLOW_BASELINE_MEASURE), or over MCP with `ddflow_configure`.",
        choices=("auto", "off"),
        strictest=("off", "no extra suite run is started by a gate"),
    )

    single_flight: str = knob(
        "on",
        doc="Whether at most ONE baseline measurement runs per project at a time (B2520186988). 'on' (default): a gate that would start a measurement while another one is alive (any sha; the claim is a pid-checked marker under `.ddflow/local/baseline-store/`, a marker whose run is gone is cleared) starts nothing and reports the running one. Main moves every few minutes and a whole-suite measurement takes hours under load, so one run per new sha piled up and slowed every other suite run. 'off': one run per sha, as before. Change it for the project (`ddflow config baseline.single_flight off`), for this machine (add --local), per run (DDFLOW_BASELINE_SINGLE_FLIGHT), or over MCP with `ddflow_configure`.",
        choices=("on", "off"),
        strictest=("on", "at most one baseline measurement is alive at a time"),
    )
    max_behind: int = knob(
        150,
        doc="How many commits behind a gated sha a recorded baseline may be and still stand in for its own (B2520186988). A gate whose sha has no record looks for the NEWEST complete record of an ANCESTOR of that sha at most this many commits back. With one, no whole-suite measurement is started and the failing tests run once more on the sha itself: a test red there too is baseline-red, one that passes there is new and still fails, whatever the older record says; the gate evidence names the sha the record came from and how far behind it was. A record of a commit that is not an ancestor is never read. The same number caps a measurement: a sha more than this many commits behind its branch's tip is not measured (it is obsolete before it would finish). 0 reads exact-sha records only and measures every sha. Change it for the project (`ddflow config baseline.max_behind 0`), for this machine (add --local), per run (DDFLOW_BASELINE_MAX_BEHIND), or over MCP with `ddflow_configure`.",
        check=int_at_least(0),
    )

    count_patterns: list[str] = knob(
        factory=lambda: list(DEFAULT_COUNT_PATTERNS),
        doc="Literal patterns from the start of a failure headline, such as '{count} offenders' or '{count} of {total} failed'. The recognized {count} may stay the same or drop by the number of removed detail lines. An optional {total} must stay numerically equal, and all other text must match. An empty list requires exact headlines.",
        check=_count_patterns_problem,
    )
