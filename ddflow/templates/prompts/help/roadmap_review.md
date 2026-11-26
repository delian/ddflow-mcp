# The periodic roadmap review

The queue reviews itself on a cadence (decision `D-roadmap-review-modes`, rule
`r-roadmap-weekly-review`; the full page is `docs/guide/roadmap-review.md`). Mechanical fixes apply under a
snapshot; everything that changes intent is a PROPOSAL the operator decides.

    ddflow cadence                          what is due: roadmap_review (7 days), phase_review:<phase>,
                                            roadmap_full_review (21 days)
    ddflow roadmap review lint              what the review finds, classified
    ddflow roadmap review plan              what `run` would do; changes nothing
    ddflow roadmap review run               apply the mechanical classes, file the rest as proposals
    ddflow roadmap review rollback <run>    undo a run exactly (refused if an item changed since)
    ddflow roadmap review list              the runs and the open proposals
    ddflow roadmap review apply <RRP-id> --yes --reason "..."     a person applies one proposal
    ddflow roadmap review apply <RRP-id> --approval <id>          an agent, with a person's approval

## The mechanical classes (a closed list)

`stale_needs` (a need on a done, abandoned or missing item), `moved_globs` (a glob a recorded rename
moved), `exact_duplicate` (an exact copy of an older open, unclaimed task: abandoned, dependents
re-pointed) and `wave_restamp` (an out-of-date wave tag). Never a claimed or leased item, never one with a
branch, never one that changed since the snapshot. `[roadmap].mode` is `apply-safe` (default), `propose`
or `off`; `[roadmap].mechanical_classes` narrows the list, never extends it.

## The agent review (read-only)

    ddflow roadmap review prepare [RUN]            write the slices, the briefs and a findings/ directory
    ddflow roadmap review full [RUN] [--phase P]   prepare, then start one reviewer per slice
    ddflow roadmap review collect <RUN>            check all findings together, file them as proposals
    ddflow roadmap review stop <RUN>               start no more
    ddflow roadmap review check <FILE>             validate one findings file

Reviewers write only `findings/<slice>.json`; a finding is always a proposal. The launcher is
`[roadmap].reviewer_launch` (a command template, machine-local layer only); without it `full` prepares
the run and prints each brief for the lead. `--phase P` reviews one phase: due when its first task
becomes claimable and weekly while it changes.

## Knobs

`[roadmap]`: `mode`, `review_every_days`, `full_review_every_days`, `phase_review_every_days`,
`phase_review_on_start`, `phase_review_max_due`, `mechanical_classes`, `max_mechanical`, `max_proposals`, `max_bugs_per_run`,
`check_max_bytes`, `domain_by`, `domain_tasks`, `body_max_chars`, `max_findings`, `reviews_dir`,
`reviewer_launch`, `max_reviewers`, `reviewer_timeout_s`. `ddflow config --explain` documents each.
Over MCP: `ddflow_view action=roadmap op=<lint|check|run|plan|apply|rollback|list|prepare|full|collect|stop>`.
