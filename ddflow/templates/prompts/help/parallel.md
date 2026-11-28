# Several agents at once

Every agent works in its own git worktree, and the queue is what stops them colliding.

**First, say who you are.** Identity is what attributes every claim, gate outcome and
review, and unasked it is derived from the WORKING TREE — so several agents or subagents
sharing one tree all resolve to the same name, their work merges into one identity, and
a review gate compares an agent with itself and passes. Nothing errors.

    ddflow_identify(agent="reviewer-2")   over MCP: declares it for the connection
    ddflow --agent reviewer-2 ...         one CLI invocation
    DDFLOW_AGENT=reviewer-2               a harness that spawns agents

Innermost wins. One agent per worktree needs none of this; several in one tree need it,
and there is no signal that would let ddflow work it out for them.

    ddflow claim <id>              lease + worktree; exit 3 = refused, with the reason
    ddflow claim <id> --no-worktree   for work that edits nothing

`claim` refuses when another agent holds the item, when a dependency is unmet, or when
the item's globs overlap something already in flight. The parallelism cap does NOT hold
a claim for a NAMED item: `claim <id>` grants it whatever the cap says. The cap decides
only which items `next` OFFERS in the ready list, and names the rest as held by the cap.
**The refusal is the feature** — it names the conflicting item and its holder, so the
answer is "take a different one", not "wait and hope".

When there is no different one, wait on the event rather than on a timer:

    ddflow wait --item <id>        sleeps until <id> can be claimed; exit 0 = claim now
    ddflow wait                    ... until anything is ready

It watches the log and returns the moment the holder completes, releases or lets its
lease lapse, naming what freed it. Run it as a background process and the harness wakes
the agent when it exits — no polling, and no person saying "try again". Exit 2 means
the deadline passed, or that waiting cannot help (a cycle, an operator's hold, a
dependency nobody is working on), with what to do instead. The holder hears about it
too: `heartbeat` lists who is waiting on its item, and `release` / `complete` name the
agents they woke.

How many items may be in flight is the **parallelism limit**, set by `schedule.parallel`:

- `auto` (the default) — the limit adapts between `schedule.max_parallel_min` (2) and
  `schedule.max_parallel_max` (8), starting at `schedule.max_parallel_tasks` (4). It rises
  by one after ten healthy minutes with the limit actually reached, and falls by a quarter
  when a signal (load per core, memory or disk pressure, reviewer latency, gate or merge
  failures) is bad on 3 of the last 4 samples. Samples are taken as commands run -- there
  is no daemon -- and kept in the git-ignored `.ddflow/local/flow/`; the limit is derived
  on this machine and never committed.
- `fixed` — `schedule.max_parallel_tasks` is the ceiling, not an exact live limit. Fixed
  mode still samples signals and may lower admission down to `schedule.max_parallel_min`
  or pause admission; it never raises above the fixed ceiling.

Every live lease counts, worktree or not: a review task occupies an agent just as a coding
task does. A shrink never touches a running lease; it only stops new admissions.
`worktree.max_parallel` caps how many worktrees may exist: 0 (the default) follows the
limit -- it is not unlimited -- and a number is an independent cap. A claim that made no
tree does not count against it. Both are counted across the WHOLE queue, not the slice you
asked about.

`schedule.reserved_slots` (default 0) keeps that many slots of the limit for bug fixes and
tasks tagged `schedule.reserved_tags` (default `ddflow-gap`): ordinary work holds at most the
limit minus it, a reserved slot with no such work stays free, and reserved work may also use
any ordinary slot. One slot of a cap always stays ordinary. `next`, `status` and `brief` say
how many are reserved and for what.

`ddflow status` and `ddflow brief` print the limit in force on one line: `parallel: 6
(auto: ceiling 8; limited by load per core)` or `parallel: 4 (fixed)`. "limited by
independent work" means every ready item that can run beside what is in flight is already
offered: more agents would have nothing to do.

    ddflow config schedule.parallel fixed                 back to a fixed number
    ddflow config --local --set schedule.max_parallel_max 6   this machine's ceiling

**What `next` offers never overlaps itself.** The free slots are filled in priority order,
but an item whose globs overlap one already offered in the same answer is not offered with
it (the second claim would be refused): it stays queued, blocked as `conflict` with
"globs overlap <id> ... offered in this plan", and the next independent item takes its
slot. It is not held by a cap, so `status` counts it separately ("N overlap an offered
item" against "N held by the parallelism cap"), and it becomes offerable once the item it
overlaps is done or released. Globs listed in `shared_globs` overlap nothing. When no two
ready items overlap, the offer is exactly the priority order.

When the ready set is larger than the free slots, **bug fixes get them first**
(`schedule.bugs_first`, on by default): a task tagged with one of `flow.bugfix_tags` or
`flow.hotfix_tags`, or named by an open bug record, is offered before any feature, and
priority orders each group. `bugs_first = false` orders by priority alone.

**Planning lanes without conflicts** (read only, no event written):

    ddflow next --lanes 3 [--per-lane K] [--phase P]   N conflict-free lanes, first claim each
    ddflow next --related ITEM                         what the same lane does next, in sequence
    ddflow next --independent-of A,B                   what a NEW parallel lane can take

Items linked by needs or overlapping globs share ONE lane in dependency order; independent
groups spread over the lanes in the optimizer's order, balanced by `size:` tags (`[next]
size_weights`, `unsized_weight`). Hub files (`[lease] shared_globs`, `[next] shared_ok_globs`)
join nothing; an item a live lease holds is excluded and named; `--ignore-cap` plans the
cap-held items too. `--per-lane` defaults to `[next] per_lane`. MCP: `ddflow_next` with
`lanes`, `per_lane`, `related` or `independent_of`. Prompt example: "plan 3 lanes for the bugs phase without conflicts".

## Whole suites queue, and wait for load

Full test suites share one host-wide lock (`[ci].suite_wait_s` is how long a run waits). The
number that may run at once is `[suites].max_concurrent`; 0 (default) derives it from the cores
(`[suites].cores_per_suite` each, never under `[ci].max_concurrent_suites`). A second suite is
also held while the host load is over `[suites].load_ceiling_per_core` (a lone suite never is),
and the wait says why and shows the load. The wait is queue time: the per-test timeout starts
when the suite is admitted, never before.

The queue is not plain first in, first out: a fix of red main and the merge-queue integrator go
first, then a phase's closing run, then an item's run, then a baseline measurement; within a class
the shortest predicted run (the median of the measured runs of its kind) goes first. A run that has
waited `[suites].max_wait_factor` times its own cost goes first whatever arrives, and one agent
leads at most `[suites].agent_share` of the waiting runs. The wait line reads `you are #4 in the
queue, estimated wait 14m (3 ahead, predicted 31m)`. A class is read from the holder label by
`[suites].class_patterns` unless the caller names one.

Every `ci` run also records how long each test and each test file took, into
`.ddflow/local/durations.json` (the median of the newest `[suites].durations_keep` runs per id,
the file bounded by `[suites].durations_max_mb`). `[suites].record_durations = false` switches it
off; a run whose pytest wrote no readable report records `unavailable`, never a zero. Later work
(test tiers, shard balance, the queue's cost prediction) reads this store.

## The log never conflicts

Each agent appends to its own shard, so two agents writing at the same moment produce no
merge conflict — ever. Order comes from a Lamport clock rather than wall time, because
two machines have two clocks and sorting a merged history by timestamp interleaves them
wrongly.

## When an agent disappears

Its lease expires and its worktree is still there, with its work in it. See
`ddflow help recovery` — nothing is stolen, and nothing is thrown away.

## A gate result is reused for the same tree

A `ci` or `unit_tests` command gate that already ran on the same code tree, command and
environment is not run again: it is recorded with the same outcome and the evidence `cached from
run <key> of <time>` (`cached: true`, the original seconds in `cached_elapsed_s`). The key is the
tracked files minus `.ddflow/` and `[gates].doc_globs` documents (a dirty tree by its content),
the gate, the command, the Python version, the dependency lock files and `[resultcache].env_vars`;
any change misses. Only `passed` and `failed` are stored, never `unavailable` or `partial`; a
stored `failed` is served only with `[resultcache].reuse_failed` (a rerun is how a flake is told
from a failure); an entry that does not read back whole is a miss. The cache is per project under
`.ddflow/local/resultcache`, bounded by `[resultcache].keep_days` and `max_mb`;
`[resultcache].enabled = false` turns it off.

## A full pass survives main moving when the move reaches no test

A phase closes on a full-suite pass newer than its last merge. When main moved since the pass (it
records the commit it ran on), `ddflow complete` asks `revalidate.assess`: the paths that differ,
minus `.ddflow/` and documents, are looked up in the test closure. None reached: the pass still
counts, recorded as a pass with the note `unchanged by delta`. Some reached with no hub: only those
tests are needed, recorded as `full on A plus selected on delta B` (partial when the selection
fell back, never a silent pass). A hub or test infrastructure in the delta, or git or the selector
unable to say: the full run is needed.

## A lane behind main is brought up to date once

Before a `ci` or `unit_tests` gate starts (and when a claim binds an existing tree), a worktree
that is behind its base takes the base in once, so a failing test is compared with the base the
branch contains and not a main that has moved on (B1c1e1c9213). A conflict is reported and never
resolved; uncommitted work, a merge in progress and the primary checkout are never touched; a
branch whose ci or unit_tests already passed is left alone. With the sync off, or a conflict the
user chose to let through, the baseline is measured at the branch's merge-base with its base.

Four ways to steer it, one result: the file (`[worktree]` in `.ddflow/config.toml`), the CLI
(`ddflow config --set worktree.auto_sync false`), MCP (`ddflow_configure` with
`set="worktree.auto_sync"`, `value="false"`) and a plain prompt, which the agent turns into
either. Knobs: `auto_sync` (default on), `auto_sync_when` (`claim`, `gate`, `both`),
`auto_sync_strategy` (`merge`, the default, or `rebase`, which rewrites the branch and is used
only when chosen), `auto_sync_refuse_on_conflict` (default on: the gate does not start on a
conflict). Prompt examples: "do not move my lane onto main before gates" (sets `auto_sync`
false); "rebase lanes onto main instead of merging" (sets `auto_sync_strategy` to `rebase`);
"on a sync conflict run the gate anyway" (sets `auto_sync_refuse_on_conflict` false).

## A rerun runs the tests that failed last time first

After a failed `ci` gate, the next `ddflow ci run` of the item runs its previously failing test
ids first (then the tests of the files your diff touches), so a test that is still broken fails
in seconds, and the gate evidence records `ran_failed_first` and `first_failure_at_s` in
`ci_scope`. To see the ids: `ddflow ci failed-first --ref <item>` (MCP: `ddflow_ci` with
`action=failed-first`, `ref=<item>`). Off: `ddflow config --set suites.failed_first false`; the
count is `suites.failed_first_max_ids` (default 50). A missing ids file is the ordinary order.

## Refreshing main's pins (one lane)

When main moves, several pin files go stale together. The refresh is one lane's job:

    ddflow pins refresh-main [--only RECIPE] [--approval ID]   (MCP: ddflow_pins document=refresh-main)
    ddflow pins refresh-main --check                           who owns it, and what is stale

It takes a machine-local owner record, finds the stale pins, re-records them one recipe after
another through `pins regenerate` (an agent still needs each recipe's approval: `--approval`
answers the first one re-recorded; a refused recipe stops the refresh and the lane keeps the
record while it waits), and releases the record when nothing is left stale. A second caller is
refused with the owner named (exit 3) and re-records nothing. Commit the files through the
normal merge. ci's pins precheck reads the record: a pin stale on main is reported as main's,
with the owner, apart from a pin the item itself made stale. `[pins].refresh_main_ttl_s`
(default 7200) is how long a lane keeps the record before another may take it.

## Conflicts in regenerable files (the `[regen]` section)

A pin file is derived from sources, so a conflict in it is re-derived, never settled by picking a
side. `[regen]` declares the policy per recipe of `.ddflow/pins.toml`; every default is the safe
one (report, a warning, main stays red, nothing committed). Today the section is configuration
only; the sync, status and refresh items read it as they land.

    ddflow config --explain --filter regen.               every [regen] knob and what it means
    ddflow config regen.conflict_class regenerate   re-derive a conflicted pin (report|regenerate|block)
    ddflow config regen.recipe_classes '["readme-knobs=regenerate","golden-snapshots=report"]'
    ddflow config regen.stale_status classify       warn|classify|off
    ddflow config regen.auto_commit propose         off|propose|commit

MCP: `ddflow_configure` with `key=regen.conflict_class value=regenerate` (no separate pins action:
the tools-list budget). Golden snapshots are data-only as ADDITIONS ONLY (`regen.data_only`,
default `additions`): a regeneration may add lines, never change or remove one; such a diff stays
blocking. Caps: `regen.max_regens_per_day` (10), `regen.max_regens_per_sha` (1),
`regen.max_diff_lines` (2000).
