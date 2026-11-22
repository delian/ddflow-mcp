"""The `[cadence]` section: its dataclass, the values it accepts and its knob docs.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from typing import Any

from ._docs import declare, float_between, int_at_least, int_between, knob

_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


def _calendar_date(v: Any) -> str:
    """'' for a real `YYYY-MM-DD` calendar date, else why not -- an invalid date in the file
    is refused at load instead of reaching `ddflow cadence` (AU-config-types). The month/day
    ranges come from `calendar.monthrange`, not a datetime parse: the shared timestamp parser
    lives in `core.clock`, which this layer may not import."""
    if not isinstance(v, str):
        return "must be a calendar date YYYY-MM-DD"
    m = _DATE_RE.fullmatch(v)
    if not m:
        return "must be a calendar date YYYY-MM-DD"
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    day_ok = False
    try:  # monthrange raises for a month outside 1..12
        day_ok = 1 <= day <= calendar.monthrange(year, month)[1]
    except ValueError:
        pass
    if not day_ok:
        return "must be a calendar date YYYY-MM-DD"
    return ""


@declare("cadence")
@dataclass
class CadenceConfig:
    """Periodic whole-repo passes that a per-task gate structurally cannot do."""

    integration_tests_every_tasks: int = knob(
        5,
        doc="Run the FULL test suite (`ddflow ci run --full`) after this many completed tasks. An item's ci and unit_tests gates run only the tests its change reaches (D-test-economy-r2), so this pass, the merge queue's batch run and the phase-end acceptance are where the whole suite runs and cross-task interaction regressions show.",
    )
    architecture_review_every_phases: int = knob(
        2,
        doc="How often to run a whole-repo architecture/complexity review. Catches structural drift no per-diff reviewer can see.",
    )
    mutation_tests_every_phases: int = knob(
        3,
        doc="How often to mutation-test the suite. A green suite that survives mutation is measuring patience, not coverage.",
    )
    dedupe_sweep_every_tasks: int = knob(
        4,
        doc="How often to run the cross-file duplication sweep. Per-task dedupe sees only its own diff; drift between two copies needs a repo-wide comparison.",
    )
    lessons_pass_every_phases: int = knob(
        4,
        doc="How often to consider a lessons compression pass, in addition to the growth trigger.",
    )
    max_missed: int = knob(
        1,
        doc="How many scheduled runs a cadence may have skipped before `doctor` reports it. 1 (default) means 'being due is not a finding -- never firing is'. A cadence scheduled repeatedly that has fired zero times is the failure this measures: on the project ddflow was extracted from, three wakeups were scheduled, none fired, and the 12-hour stall was only noticed because an undesignated mechanism did the work instead.",
    )
    #: `name=days` for passes that are due by the CALENDAR, not by completions.
    every_days: list[str] = knob(
        factory=list,
        doc='Passes that fall due by the calendar rather than by completed work, as `name=days`: ["bug_hunt=7", "dedupe_sweep=7"]. A name equal to a count-based pass (dedupe_sweep, integration_tests, ...) REPLACES it. `ddflow cadence` reports one due when `cadence --ran <name>` has not been recorded within that many days -- or ever, so a weekly pass that has never run is due now rather than silently never. For a rule like \'a bug hunt every week\' that otherwise lives only in prose, which is where it stops happening.',
    )
    recall_recheck_s: int = knob(
        1800,
        doc="Seconds between periodic re-scorings of the pre-recorded lessons against an item a worker still holds, re-surfacing any it re-violates mid-work (`services/recall`, Bcd5871e71b). 0 turns the mid-work recheck off. The run is recorded as `cadence.ran recall_recheck:<item>`, so the next scoring waits this long after the last and a heartbeat storm never busy-loops the recall engine.",
        check=int_at_least(0),
    )
    recall_recheck_max: int = knob(
        3,
        doc="How many mid-work lesson re-scorings one item may cause before it goes quiet. 0 is no cap. A small number keeps the reminder occasional rather than a nag; the interval `recall_recheck_s` still bounds how fast it can run.",
        check=int_at_least(0),
    )
    recall_recheck_floor: float = knob(
        0.20,
        doc="Cosine similarity (0-1) a lesson must reach against the held item to be re-surfaced mid-work (`recall_recheck_s`). Its own floor, not `[dedupe].show_floor`: that is the score of a likely DUPLICATE (0.35), and related text scores far lower. Tuned on 40 recent tasks against the 139 live lessons: the best match per task had median 0.16 and maximum 0.44; at 0.20 sixteen tasks got a lesson and the ones read were on topic, at 0.15 the matches were already noise. Lower it to hear more, raise it to hear less.",
        check=float_between(0, 1),
    )
    unproven_since: str = knob(
        "2026-10-20",
        doc="Phases created on or after this date (YYYY-MM-DD) that have had zero completions in `unproven_window_days` are listed by `ddflow cadence` as unproven with a review-by date. Report only.",
        check=_calendar_date,
    )
    unproven_window_days: int = knob(
        30,
        doc="Days with zero completed tasks under a phase (created after `unproven_since`) that make `ddflow cadence` list it as unproven; review-by = created + this many days.",
        check=int_between(1, 36500),
    )
