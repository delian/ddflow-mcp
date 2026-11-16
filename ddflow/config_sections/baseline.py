"""The `[baseline]` section: the per-sha baseline store (GM-baseline-store) and how the ci and
unit_tests gates read it (GM-baseline-wire).

A new file here is a new section, nothing more registers. The store
(:mod:`ddflow.services.baseline_store`) reads ``keep`` to prune what it remembers. Later
baseline tasks (rerun-alone, known-red registry) add their knobs here too.
"""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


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
        "auto",
        doc="Whether a gate that judged a failure on a sha with no complete record starts ONE detached run that records it (GM-baseline-wire): the unit_tests command whole on a scratch checkout of the sha, then each failure alone, a failure that passes alone being recorded flaky, not baseline-red. 'auto' (default) starts it once per sha (a second gate or lane at the same sha sees it running); 'off' never starts one, so only an existing record is read. The run takes the host suite slot like any suite run. Change it for the project (`ddflow config baseline.measure off`), for this machine (add --local), per run (DDFLOW_BASELINE_MEASURE), or over MCP with `ddflow_configure`.",
        choices=("auto", "off"),
        strictest=("off", "no extra suite run is started by a gate"),
    )
