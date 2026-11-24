# Derived job facts (SJ-facts)

The named values a scheduled job's condition may read (`services/jobfacts*.py`). None is stored
(r-derive-dont-store): each is computed when asked from the folded state, the Clock port's `now`, git (the
`Git` port; its fake runs real git in a throwaway repository) and, for main, `services/mainwatch`. The names
and types below are the contract of the condition grammar (SJ-when-grammar); they are pinned by
`tests/test_jobfacts.py`.

| Fact | Type | Arguments | Meaning |
|---|---|---|---|
| `churn_lines` | int | `since` (`last_run`, `<N>d` or a commit), `globs` | lines added plus deleted between the baseline and HEAD over the globs, minus `[scheduler].facts_churn_exclude` (lockfiles, generated output, snapshots, `.ddflow/`) |
| `files_touched` | int | `since`, `globs` | files changed between the baseline and HEAD over the globs |
| `main_red` | bool | | main's last verified state is red |
| `open_bugs` | int | `globs` | open bugs; with globs, those of items whose own globs overlap them |
| `queue_idle` | bool | | no item is held under a live lease |
| `idle_for_minutes` | float | | minutes since the newest lane, session or lease event: no agent activity (the schedule's own records do not count) |
| `age_days` | float | | days since the job last ran, else since it was defined |
| `first_run_wait_s` | float | | seconds a calendar job that never ran still waits for its first real run: one full interval from its definition (else the project's first event); 0 once it ran |
| `advisories_new` | int | | new dependency advisories; unavailable until SEC-deps lands |

`since=last_run` reads the sha the job's last `cadence.ran` recorded in its evidence, else the commit current
at that run's time; a job that never ran has no baseline.

## Unavailable is not false

A fact that cannot be computed is `FactValue(available=False, reason=...)`: git failed, the commit is not in
the repository, there is no baseline, the source is not installed, or the git call cap was reached. It is never
`0` or `False`. The reason is shown by the dry run.

## Bounded and cached

One evaluation (`FactCtx`) asks git at most `[scheduler].facts_max_git_calls` times (default 6); identical
questions are asked once, and a fact is evaluated once per (name, arguments). Only committed history is read:
the same HEAD gives the same value whatever the working tree holds.

## Dry run

`jobfacts.dry_run_report(ctx, [(name, args), ...])` is what a pass shows BEFORE it changes state: each fact
it would read with its arguments, type, value or the reason it has none, and the git calls used. It reads only.

## First-run grace

`first_run_wait_s` and the pure `jobfacts_state.first_run_wait` are the rule "the first real run of a
maintenance job waits one full interval". They are NOT yet applied to the built-in `[cadence]` passes: those
are due when never run by a recorded design (`ddflow cadence` and `schedule due` agree on it), so applying the
grace is a decision about both evaluators, tracked as SJ-first-run-grace.
