# The periodic roadmap review

[Back to the README](../../README.md). The work queue reviews itself on a cadence, so the roadmap stays
relevant, consistent and current: stale dependencies fixed, wave tags re-stamped, exact duplicates
folded, and everything that CHANGES INTENT put in front of the operator as a proposal. The decision is
`D-roadmap-review-modes`; the project rule is `r-roadmap-weekly-review`; `ddflow help roadmap_review`
prints the short form of this page.

## What runs when

| pass | default | what it does | agent? |
|---|---|---|---|
| `roadmap_review` | every 7 days (`[roadmap].review_every_days`) | the DETERMINISTIC queue review: `ddflow roadmap review run` | no |
| `phase_review:<phase>` | when the phase's first task becomes claimable; then weekly for a phase that changed (`[roadmap].phase_review_every_days`, 7) | an agent reviews that phase: `ddflow roadmap review full --phase <phase>`, then `collect` | yes, read-only |
| `roadmap_full_review` | every 21 days (`[roadmap].full_review_every_days`) | an agent reviews every phase, task and open bug: `ddflow roadmap review full`, then `collect` | yes, read-only |

Each is a cadence row: `ddflow cadence`, `ddflow brief` and `ddflow doctor` list it as due and print the
command to run. A period of `0` turns that pass off. A `[cadence] every_days` entry of the same name
replaces the default.

## The deterministic review: `run`

`ddflow roadmap review lint` reads the queue and classifies what it finds. `ddflow roadmap review run`
(or `plan`, the same with nothing changed) then acts on it, by `[roadmap].mode`:

* `apply-safe` (default): applies ONLY the allow-listed mechanical classes, in one atomic batch under a
  before-state snapshot, and files everything else as a PROPOSAL;
* `propose`: applies nothing, and files the mechanical findings as proposals too;
* `off`: does nothing.

The mechanical classes are a CLOSED list, narrowed (never extended) by `[roadmap].mechanical_classes`:

| class | what is applied |
|---|---|
| `stale_needs` | a `needs` naming an item that is done, abandoned or missing is removed |
| `moved_globs` | a glob naming a path a recorded rename moved is rewritten to the new path |
| `exact_duplicate` | an exact copy (kind, phase, title, body, globs, needs) of an OLDER open, unclaimed task is abandoned, its dependents re-pointed to the older |
| `wave_restamp` | an out-of-date `wave:N` tag on an incomplete task is corrected |

A mechanical change never touches a claimed or leased item, an item with a branch, worktree or pull
request, or an item that changed since the snapshot; it refuses when the queue changed while it was
planned; a duplicate with open children, an open dependent that is someone's work, or a chain of
duplicates takes one link per run. A run applies at most `[roadmap].max_mechanical` findings (200); the
rest wait for the next run. Every change is an ordinary logged event, and the run's audit record carries
each changed item's before-state.

### Rollback

`ddflow roadmap review rollback <run>` restores every item the run changed EXACTLY, and reopens an
abandoned duplicate. It is refused, naming the items, when any of them changed since the run: nothing is
half-restored. `ddflow roadmap review list` shows the runs, whether each was rolled back, and the open
proposals.

### Baseline-red bugs that no longer reproduce

`run` (and `plan`) also recheck every open bug tagged `baseline-red`, the ones a ci or unit_tests gate
files when its failing tests fail on the base too. The failing test ids are read back from the bug's
summary, and each bug's ids are run together, once (tests that fail only in combination still fail),
on the tip of the base branch the bug was filed against (one scratch checkout per base), with the project's unit_tests command and
`-rA`; each id reads its own result from pytest's short test summary. When every id of a bug passes on that commit, the run files an
`obsolete_baseline_red` PROPOSAL on the bug's fix task, naming the bug, the tests and the commit (bugs
that share a fix task are named in one proposal). It never closes the bug or abandons the task: the
operator does that by hand after reading the evidence, then REJECTS the proposal (it carries no change,
so `apply` refuses it: "do it by hand, then reject it").

A run that skipped, deselected, xfailed or errored any test (pytest cannot pin those to one id, so
no id of that bug passes), a file that collects no test, a test the
base no longer has, a command that does not run pytest, a missing unit_tests gate or a run with no
verdict is reported in the run's notes, never read as a pass. A fix task is not proposed while another
of its open bugs (any bug naming it, tagged or not) still fails or was not rechecked. A bug whose
proposal is open, accepted or rejected is not rechecked again; each run names a decided one with
the command that expires it, which re-arms the recheck; at most `[roadmap].max_proposals` fix tasks and `[roadmap].max_bugs_per_run` bugs are rechecked per run
(a fix task's bugs are never split; one larger than the bound runs alone, with a notice; each run starts
after the fix task the previous run rechecked last, so a group that stays red cannot starve the rest)
and the rest are named in
the notes.

## Proposals and the approval route

Everything else is a proposal: a record of the `proposal` kind (`RRP-<key>`, tags `roadmap-review`, its
class and an `rrkey:` tag that keeps one finding from being filed twice while it is open), capped per
kind by `[roadmap].max_proposals`. A proposal changes the queue only through

    ddflow roadmap review apply RRP-<key> --yes --reason "<why>"      # a person
    ddflow roadmap review apply RRP-<key> --approval <id>             # an agent, with a person's approval

The verb is `roadmap.apply`: an agent's `--yes --reason` is NOT accepted, it must spend an approval the
operator gave (`--approval request` files one). The proposal is checked against the queue as it is NOW; a
finding that no longer holds is refused. After it applies, the proposal is `accepted` and the change has
a run id that `rollback` undoes. Reject a proposal with `ddflow proposal edit <id> --state rejected`; a
rejected one is not filed again. Completing a phase, rewriting a description, combining tasks and closing
a bug are never applied by the review: they stay the operator's, by hand.

## The agent review: `prepare`, `full`, `collect`

An agent review is READ-ONLY. `ddflow roadmap review prepare [RUN]` splits the open work into slices
(`[roadmap].domain_by`, `domain_tasks`), writes a run directory under `[roadmap].reviews_dir`
(`.ddflow/local/reviews/<run>/`, git-ignored): one data file and one rendered brief per slice, the
decisions and rules, the open bugs, an index of every open item, a manifest, and an empty `findings/`
directory, the ONLY place a reviewer writes. Bodies are cut at `body_max_chars`; a reviewer files at most
`max_findings`. The instructions are the shipped template `roadmap_review` (override it in
`.ddflow/prompts/roadmap_review.md`).

`ddflow roadmap review full [RUN] [--phase P]` prepares a run and starts one reviewer per slice with the
operator's launcher `[roadmap].reviewer_launch`, a command template with the closed placeholders
`{brief}`, `{findings}`, `{slice}`, `{run}`, `{dir}` and `{stop}` (each shell-quoted), run detached under
`reviewer_timeout_s`. It starts at most `max_reviewers`. The launcher starts a program, so it is read ONLY
from the machine-local layer (`ddflow config --local roadmap.reviewer_launch ...`) or the environment:
from the committed config file it is refused. The launcher is the operator's own command in the operator's own environment: whatever a reviewer agent needs (an API key, a model, tool permissions) is that command's business, and `ddflow` hands it nothing else. With no launcher the pass only prepares the run and prints
each slice's brief for the lead to hand to a reviewer.

`ddflow roadmap review collect <run>` reads the findings files (never more than `check_max_bytes`),
checks ALL findings together (an unknown or settled id, a finding that claims to be mechanical, a fix task
made to wait for a feature, a cycle across the whole set, an edge to a task nothing may wait for and an
abandon whose own reason says not to are refused by name) and files what passes as PROPOSALS. It records
the pass (`roadmap_full_review`, or `phase_review:<phase>` for a scoped run) once every slice has
answered; `--yes` records it with gaps. `ddflow roadmap review check FILE` validates one findings file
the same way. `ddflow roadmap review stop <run>` writes the run's `STOP` file: nothing more starts.

## Every knob

All in `[roadmap]`; each is set in `.ddflow/config.toml`, with `ddflow config roadmap.<knob> <value>`, and
documented under `ddflow config --explain`.

| knob | default | meaning |
|---|---|---|
| `mode` | `apply-safe` | `apply-safe`, `propose` or `off` |
| `review_every_days` | `7` | the deterministic review's period |
| `full_review_every_days` | `21` | the full agent review's period |
| `phase_review_every_days` | `7` | a changed phase's re-review period |
| `phase_review_on_start` | `true` | review a phase when its first task becomes claimable |
| `phase_review_max_due` | `10` | the most `phase_review` rows one cadence listing shows |
| `mechanical_classes` | all four | narrows what `run` may apply |
| `max_mechanical` | `200` | the most findings one run applies |
| `max_proposals` | `50` | the most proposals one run files per kind |
| `max_bugs_per_run` | `50` | the most baseline-red bugs one run rechecks on the base (whole fix tasks; 0 = no bound) |
| `check_max_bytes` | `4000000` | the largest findings file `check` and `collect` read |
| `domain_by` | `phase` | how the open work is sliced (`phase` or `all`) |
| `domain_tasks` | `80` | the most tasks one reviewer slice holds |
| `body_max_chars` | `4000` | text longer than this is cut in a reviewer's data file |
| `max_findings` | `80` | the most findings one reviewer files |
| `reviews_dir` | `.ddflow/local/reviews` | where a prepared run is written (inside the repository) |
| `reviewer_launch` | empty | the launcher template (machine-local only) |
| `max_reviewers` | `40` | the most reviewers one `full` starts |
| `reviewer_timeout_s` | `3600` | seconds one reviewer may run |

Related, in their own sections: `[sync].notify` and `relevant_commits` tell an agent its base moved, and
`[freshness].warn_commits` and `block_commits` tell it at claim that a task has drifted from the code.
`ddflow brief` carries both lines too, for the item it is about: the one-line "main moved" notice (once
per change of the base's tip, under `[sync].notify`) and the drifted-task paragraph (under
`[freshness].warn_commits`; each list in it names four and counts the rest). They are only there when
there is something to say, so the brief costs no more on a quiet tree.

## From an agent, over MCP

There is no tool of its own: the operations are `op` values of the existing `ddflow_view` tool with
`action=roadmap` (`id` carries a proposal, run or file; `phase` scopes `prepare` and `full`; `approval`
carries a person's approval for `apply`). The dry run is `op=plan`.

    ddflow_view action=roadmap op=lint                       # what the review finds
    ddflow_view action=roadmap op=run                        # apply the mechanical classes, file proposals
    ddflow_view action=roadmap op=apply id=RRP-3fa9 approval=Q1c2d3e4f5a
    ddflow_view action=roadmap op=rollback id=rv-20261122101500-ab12cd

A prompt that asks for the review: "Run the roadmap review with `plan`; if the mechanical findings look
right, `run` it, and list the proposals it filed for me to decide. Do not apply a proposal yourself."
