"""The `[roadmap]` section: the periodic review of the work queue (D-roadmap-review-modes).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from ._docs import declare, knob


def _days(v: Any) -> str:
    """A period in days: a finite number, 0 (off) or more."""
    ok = isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v) and v >= 0
    return "" if ok else "must be a finite number of days, 0 (off) or more"


#: The classes the review may apply on its own (D-roadmap-review-modes). A copy of
#: `services.roadmap_review.classes.MECHANICAL`, which a test keeps equal: this layer may not
#: import a service.
MECHANICAL_CLASSES = ("stale_needs", "moved_globs", "exact_duplicate", "wave_restamp")


def _classes(v: Any) -> str:
    """A list of names from the closed allow-list: configuration narrows it, never extends it."""
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        return "must be a list of class names"
    bad = [x for x in v if x not in MECHANICAL_CLASSES]
    return f"unknown class {bad}: the allow-list is {list(MECHANICAL_CLASSES)}" if bad else ""


def _count(v: Any) -> str:
    ok = isinstance(v, int) and not isinstance(v, bool) and v >= 0
    return "" if ok else "must be a whole number, 0 (none) or more"


@declare("roadmap")
@dataclass
class RoadmapConfig:
    """The periodic review of the work queue: phases, tasks and open bugs checked for relevance,
    dependencies, waves, duplicates, obsolescence and descriptions."""

    mode: str = knob(
        "apply-safe",
        doc="What `ddflow roadmap review run` does with its findings (default `apply-safe`). `apply-safe` APPLIES the mechanical classes of `mechanical_classes` in one atomic batch under a before-state snapshot (every changed item's digest is recorded, so `ddflow roadmap review rollback <run>` restores them exactly) and files everything else as a PROPOSAL for the operator; `propose` applies nothing and files the mechanical findings as proposals too; `off` does nothing, and the cadence pass stays due. A proposal changes the queue only through `ddflow roadmap review apply <proposal> --approval <id>`, never by this knob.",
        choices=("apply-safe", "propose", "off"),
        strictest=("off", "the review changes nothing and files nothing"),
    )
    max_mechanical: int = knob(
        200,
        doc="The most mechanical findings one `roadmap review run` applies (default 200; they go in the class order stale needs, moved globs, exact duplicates, wave tags). The rest are counted in the report and taken by the next run, so a first run over a queue with thousands of stale needs stays one reviewable batch with a bounded audit record. 0 applies none.",
        check=_count,
    )
    review_every_days: float = knob(
        7.0,
        doc="How often the DETERMINISTIC roadmap review falls due, in days (default 7, once a week; the cadence pass `roadmap_review`): `ddflow cadence`, `doctor` and the session-start text list it as due when it has not been recorded within that many days, or ever. It needs no agent: it checks the open queue for stale dependencies, out-of-date wave tags, duplicates, tasks that edit the same files with no ordering edge and the other mechanical findings. Record a run with `ddflow cadence --ran roadmap_review`. 0 turns the pass off. A `[cadence] every_days` entry named `roadmap_review` replaces this default.",
        check=_days,
    )
    full_review_every_days: float = knob(
        21.0,
        doc="How often the FULL AGENT review of every phase, task and open bug falls due, in days (default 21, every three weeks; the cadence pass `roadmap_full_review`). An agent judges relevance against the project goals and rules, descriptions, contradictions between rules and decisions, obsolete work and tasks to combine, and files its findings as PROPOSALS for the operator; it never changes the queue. Record a run with `ddflow cadence --ran roadmap_full_review`. 0 turns the pass off. A `[cadence] every_days` entry named `roadmap_full_review` replaces this default.",
        check=_days,
    )
    mechanical_classes: list[str] = knob(
        factory=lambda: list(MECHANICAL_CLASSES),
        doc="Which findings the roadmap review may APPLY on its own, from a CLOSED list of four: `stale_needs` (a need on a done, abandoned or missing item), `moved_globs` (a glob naming a path a recorded rename moved), `exact_duplicate` (an exact copy of an older open, unclaimed task, abandoned with its dependents re-pointed to the older) and `wave_restamp` (an out-of-date wave tag on an incomplete task). Default all four. Narrow it to apply fewer; a name outside the list is refused, so nothing that changes intent (a new dependency, a combine, a rewrite, a phase change, closing a bug) can ever be made automatic: those are proposals for the operator. [] applies nothing.",
        check=_classes,
    )
    max_proposals: int = knob(
        50,
        doc="The most findings of one kind that a roadmap review run lists as proposals (default 50). Every finding is still counted and the report says how many were cut, so a run over a queue with thousands of overlaps stays readable and bounded. 0 lists none.",
        check=_count,
    )
    max_bugs_per_run: int = knob(
        50,
        doc="The most open baseline-red bugs one roadmap review run rechecks on the base (default 50; each bug costs one pytest run). Bugs sharing a fix task are never split across runs: a run stops adding fix tasks once the next would pass this bound, but always takes the first whole fix task, so one larger than the bound runs alone and the run says so. The rest wait for the next run and are named in its notes. 0 means no bound.",
        check=_count,
    )
    check_max_bytes: int = knob(
        4_000_000,
        doc="The largest findings file `ddflow roadmap review check` reads, in bytes (default 4 MB). A larger file is refused by name instead of read, so a reviewer cannot make the check load an unbounded document. 0 means no cap.",
        check=_count,
    )
    domain_by: str = knob(
        "phase",
        doc="How `ddflow roadmap review prepare` splits the open work among the read-only reviewer agents (default `phase`): `phase` packs consecutive phases, oldest first, into one slice until it would pass `domain_tasks` open tasks (a phase larger than that is cut into chunks of that size); `all` ignores phases and cuts every open task, in id order, into chunks of `domain_tasks`. The decisions and rules always get one slice and the open bugs their own.",
        choices=("phase", "all"),
        strictest=(
            "phase",
            "slices follow the phases, so a reviewer reads one phase's intent whole",
        ),
    )
    domain_tasks: int = knob(
        80,
        doc="The most open tasks one reviewer slice holds (default 80): a reviewer reads every body in its slice, so this bounds one agent's context. A smaller number means more slices and more agents. 0 is refused.",
        check=lambda v: (
            ""
            if isinstance(v, int) and not isinstance(v, bool) and v >= 1
            else "must be a whole number of tasks, 1 or more"
        ),
    )
    body_max_chars: int = knob(
        4000,
        doc="A task, phase, decision, rule or bug text longer than this many characters is cut in a reviewer's data file (default 4000), and the record says it was cut, so a reviewer's context holds the whole slice. 0 cuts nothing.",
        check=_count,
    )
    max_findings: int = knob(
        80,
        doc="The most findings one reviewer files for its slice (default 80, the most important first): the instructions say so and the check drops what passes it, so one chatty reviewer cannot flood the proposals. 0 means no limit.",
        check=_count,
    )
    reviews_dir: str = knob(
        ".ddflow/local/reviews",
        doc="Where `ddflow roadmap review prepare` writes a run (default `.ddflow/local/reviews`, relative to the repository, git-ignored): `<dir>/<run-id>/` holds the data files, the per-slice reviewer instructions and the `findings/` directory the reviewers write into. An absolute path is refused: a run stays inside the repository.",
        check=lambda v: (
            ""
            if isinstance(v, str) and v and not v.startswith("/") and ".." not in v.split("/")
            else "must be a relative path inside the repository"
        ),
    )
    reviewer_launch: str = knob(
        "",
        doc="The command that starts ONE read-only reviewer agent for `ddflow roadmap review full` (default empty: the pass only prepares the run and prints each slice's brief for the lead to hand to a reviewer). A template with a CLOSED set of placeholders, each replaced by its shell-quoted value: `{brief}` (the slice's instructions), `{findings}` (the one file the reviewer writes), `{slice}`, `{run}`, `{dir}` (the run directory) and `{stop}` (the STOP file a launcher may poll). Example: `<agent> <headless flags> \"$(cat {brief})\"`, where the agent and its headless and read-only tool flags come from its harness descriptor (`[headless]`, `[autonomy]`). It runs detached, from the repository, recorded as a job. It starts a program, so ddflow reads it ONLY from the machine-local layer (`ddflow config --local roadmap.reviewer_launch ...` or the environment): a value from the committed config file is refused, because an agent that can edit that file must not be able to run a command by editing it.",
    )
    max_reviewers: int = knob(
        40,
        doc="The pass budget of the agent review: the most reviewer agents one `roadmap review full` starts (default 40; the first slices, oldest phases first). The rest are listed as not started, for the lead or the next pass. 0 starts none. Each reviewer's own spend is its launcher's (`reviewer_launch`); this caps how many there are.",
        check=_count,
    )
    reviewer_timeout_s: int = knob(
        3600,
        doc="Seconds one reviewer may run before `timeout` ends it (default 3600; 0 = no limit): the launched command is run under `timeout`, so a stuck reviewer cannot hold the pass open for ever.",
        check=_count,
    )
    phase_review_every_days: float = knob(
        7.0,
        doc="How often an agent re-reviews a phase that CHANGED (default 7 days; 0 turns the weekly part off): an open phase that has BEGUN (a task started or finished, or a review was recorded), with open tasks, one of whose tasks was added, started or completed in the last period and that was last reviewed longer ago than that (or never), falls due as the cadence `phase_review:<phase>`. Run it with `ddflow roadmap review full --phase <phase>` then `collect <run>`: read-only reviewers file PROPOSALS for that phase only, and `collect` records the pass. Findings are never applied by the agent review.",
        check=_days,
    )
    phase_review_on_start: bool = knob(
        True,
        doc="Whether a phase falls due for a review the moment its first task becomes claimable (default on): the phase is open, its own needs are done, nothing under it has been started or finished yet, at least one task has all its needs done and no phase review of it was recorded. The cadence row `phase_review:<phase>` names the command to run. Off leaves only the weekly review of changed phases.",
    )
    phase_review_max_due: int = knob(
        10,
        doc="The most `phase_review:<phase>` rows one `ddflow cadence` lists (default 10, the phases whose first task became claimable first; the rest wait for the next look). 0 lists none.",
        check=_count,
    )
