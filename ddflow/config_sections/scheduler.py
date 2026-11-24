"""The `[scheduler]` section: how the lazy schedule tick behaves (SJ-tick).

Re-exported from `ddflow.config`, which assembles `Config` from every section. The tick has no
daemon (D-sched-no-daemon-r2): it runs on the next ddflow call -- brief, session start, merge,
complete -- or from `ddflow schedule tick` for an external timer."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_between, knob

#: The value a bad FILE value of a numeric knob here falls back to: the strictest, not the default
#: (as `TRIGGERS_STRICTEST_NUMBER`): a typo stops the scheduled runs rather than loosening a cap.
SCHEDULER_STRICTEST_NUMBER: dict[str, tuple[int, str]] = {
    "scheduler.max_fires_per_tick": (0, "no scheduled job fires"),
    "scheduler.clock_skew_s": (0, "no tolerance for a clock behind the log"),
}


@declare("scheduler")
@dataclass
class SchedulerConfig:
    """The lazy schedule tick: when it runs, how long it may take, how much it may fire."""

    tick: str = knob(
        "lazy",
        doc="Whether due scheduled jobs and event triggers are evaluated on their own: 'lazy' (default) evaluates them at `brief`, session start, `merge` and `complete`, at most once per `tick_min_interval_s`, and `ddflow schedule tick` always may; 'off' stops the automatic evaluation (the explicit verb still works). No daemon: nothing runs between ddflow calls unless an external timer calls the verb.",
        choices=("lazy", "off"),
        strictest=("off", "no automatic evaluation, so a typo never starts an unattended run"),
    )
    tick_budget_s: int = knob(
        10,
        doc="Seconds one tick may take before it is cut: the claim it was working on stays on the record unfinished and is taken as interrupted after `claim_ttl_s`. An integer from 1 to 3600.",
        check=int_between(1, 3600),
    )
    tick_min_interval_s: int = knob(
        30,
        doc="Seconds between two automatic ticks on this machine (the `schedule.tick` row of `.ddflow/local/ticks.json`); a second command inside the interval does not tick. The explicit `ddflow schedule tick` ignores it. An integer from 0 to 86400.",
        check=int_between(0, 86_400),
    )
    max_fires_per_tick: int = knob(
        5,
        doc="How many due jobs one tick may claim and run (the rest are left due for the next tick, and the report says so). The hourly cap across every job and trigger is `[triggers].max_fires_per_hour`. An integer from 0 to 1000; 0 stops every scheduled run without disabling any job.",
        check=int_between(0, 1000),
    )
    claim_ttl_s: int = knob(
        3600,
        doc="Seconds after which a claimed fire that never recorded an outcome is taken as interrupted (its claimant died or was cut): the tick records `interrupted` and never fires that occurrence again. While a claim is younger than this the job counts as running, so an overlapping occurrence is skipped. An integer from 60 to 604800 (a week).",
        check=int_between(60, 604_800),
    )
    clock_skew_s: int = knob(
        300,
        doc="How far the wall clock may read behind the newest fire recorded in the log before the tick fires nothing: a clock set back would otherwise run occurrences twice. The tick reports it and waits until the clock catches up. An integer from 0 to 86400.",
        check=int_between(0, 86_400),
    )
    pause_after_failures: int = knob(
        3,
        doc="How many fires of one job in a row may fail (or be interrupted) before the tick pauses it: the next occurrences are recorded `skipped` with the reason and the doctor reports the job as paused, with its last failure. Editing the job (any field) is a new definition and resumes it, as does a run that succeeds. An integer from 0 to 100; 0 never pauses a failing job.",
        check=int_between(0, 100),
    )
    facts_max_git_calls: int = knob(
        6,
        doc="How many git calls one evaluation of the derived job facts (`services/jobfacts`: churn_lines, files_touched, ...) may make: the answers are cached per evaluation, and a fact that would need a call past the cap is UNAVAILABLE, never zero. An integer from 1 to 100.",
        check=int_between(1, 100),
    )
    facts_churn_exclude: list[str] = knob(
        factory=lambda: [
            "**/*.lock",
            "**/package-lock.json",
            "**/pnpm-lock.yaml",
            "**/go.sum",
            "**/*.min.js",
            "**/__snapshots__/**",
            "tests/golden/**",
            "dist/**",
            "build/**",
            ".ddflow/**",
        ],
        doc="Path globs (git `:(glob)` pathspecs) the `churn_lines` fact leaves out: lockfiles, minified and generated output, snapshots and ddflow's own state, so a regenerated file does not read as work. Replace the list to change it; an empty list counts every path.",
    )
