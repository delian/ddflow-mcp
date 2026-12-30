<!-- ddflow:begin drivers/implement-phase ddflow=0.2.16 fmt=1 sha=077b63cb4d90 -->
# Driver: `implement phase <NAME>`

**This file is the canonical, agent-agnostic driver.** Every agent — Claude Code,
Codex, Copilot, Kilo, Cursor, or a human — follows *this* document. Per-agent files
in `deltas/` contain ONLY the handful of things that genuinely differ (how to loop, how
to ask a question, how to spawn a subagent, how to reference a file). They are deltas,
never copies.

> Why deltas and not per-agent copies: a copied driver drifts. On the project this was
> extracted from, a reworded per-agent duplicate silently accumulated three instructions
> that were false at the time of writing, while missing four gates the canonical file
> had gained. A delta removes the surface that can drift instead of policing it.

Every command below is `ddflow ...`. If your harness exposes ddflow over MCP, the
equivalent tool is named in brackets — they are the same implementation.

**To run this unattended**, use the `implement` workflow command (the MCP prompt
`implement`; `ddflow prompts show implement` in a shell). It drives this driver one item
per iteration and adds what an unsupervised run needs: the only four cases in which the
loop may stop, keeping it running across turns, when to ask the operator, and the
termination checklist. Your delta says how your harness loops it.

Terms used here (phase, task, lane, `partial`, ...) are in the [glossary](#glossary); what ddflow
enforces, and the recorded ways past it, is [defined once](#the-four-enforced-rules).

---

## 0. Open the session (once)

```sh
ddflow doctor                                    # [ddflow_doctor]
ddflow recover                                   # [ddflow_recover]
SESSION=$(ddflow --json session start --model "<your model id>" --tool "<your harness>" | jq -r .session)
ddflow session prompt "$SESSION" --text "<the operator's message, verbatim>"
ddflow brief --phase <NAME>                      # [ddflow_brief]
```

`ddflow brief` replaces reading the project's rule files and lesson corpus. It returns
the rules pointer, the ready set, and the lessons *ranked against this phase's text*,
inside a token budget. Read it instead of the corpora, not in addition to them.

**If `recover` reports anything, deal with it before starting new work.** A crashed
agent's worktree frequently contains finished work that exists nowhere else. Inspect the
named tree, salvage what is real, then `ddflow release <id>`. Never delete first.

**If the brief opens with `Upgraded ddflow A -> B: run ddflow upgrade --plan`**, ddflow was
upgraded since this project was last brought up to date (by default it only says so, once per version
on this machine for this project). Run `ddflow upgrade --plan` [`ddflow_upgrade`]: it lists what
would change by category and exits 1 while it has items. `ddflow upgrade --apply` applies
them after a backup; a config value anyone set, and every item marked for the operator, waits
for `--confirm KEY --reason WHY`: ask the operator, do not guess. `[upgrade].auto = safe`
lets ddflow apply the hooks and instructions categories itself at that moment; `off` silences
the notice. A line `restart the server` after a tool call means the MCP server predates the
upgrade: reconnect it in your client.

### One question, one command

Every command reads the whole event log, so a loop of `ddflow show <id>` costs one full read per
id. Ask the command that answers the whole question, once:

| Question | Command | Over MCP |
|---|---|---|
| Is X done? Which phase holds it, what else touches it? | `ddflow plan request "<the question>"` | shell only |
| What is done and left in that phase, and what waits on what? | `ddflow phase list --tasks <phase> --limit 0` | `ddflow_list kind=task phase=<phase> limit=0` |
| What state are these items in? | `ddflow show --compact <A> <B> <C>` | `ddflow_show id=<A> ids=[<B>,<C>] compact=true` |
| What needs a person? New bugs, merges, lanes? | `ddflow coordinator-report --since 24h` | `ddflow_coordinator_report since=24h` |
| What can start now? | `ddflow next --phase <phase>` | `ddflow_next phase=<phase>` |
| What was decided or learned about X? | `ddflow recall "<X>"` | `ddflow_recall query="<X>"` |
| Is this bug or task already filed? | `ddflow similar "<title>"` | `ddflow_similar text="<title>"` |
| Which titles contain a word? | `ddflow task list --match <word> --limit 0` | `ddflow_list kind=task match=<word> limit=0` |

A list is complete only when the shell prints no `PARTIAL` notice and an MCP result is not marked
`truncated`; `limit 0` gives 1000 rows at most, so page on with `offset` or narrow the filter. A
task recorded as done is a record, not proof that the feature works: look at its merge commit and
its tests before you say so.

---

## 1. Phase-level research (once per phase)

Before any task starts, answer the phase's open questions and record them:

```sh
ddflow research --question "<what you needed to know>" \
  --claim "<the falsifiable claim>" \
  --falsifier "<the single observation that would kill it>" \
  --probe "<the command you ran>" --probe-output "<what it printed>" \
  --verdict CONFIRMED|REFUTED|THEORETICAL --sources "<urls you actually opened>"
```

Rules that make this worth doing:

- **Probe before you claim.** Run the cheapest test that could refute the claim. Tier 0
  is "does this symbol/file/flag even exist" and is the highest-yield rung.
- `CONFIRMED` and `REFUTED` **require** a probe; ddflow refuses them without one.
  `THEORETICAL` must say why no probe was possible.
- **A rejection is as valuable as an adoption.** "We evaluated X and rejected it, here
  is the measurement" stops the next session re-researching it.
- A pass with zero CONFIRMED/REFUTED labels is a literature summary. Label it one.

**Before filing a phase's tasks, write the plan down and run `ddflow plan check <file>`.**
It flags a wildcard-directory glob, a cycle, an unknown `needs`, two tasks that can run
together whose globs collide, and a task with no acceptance (exit 1 with the findings; fix
the plan, not the check). Then `ddflow plan apply <file>` is a dry run; with `--apply
--hash <the hash it printed>` it files the tasks as PROPOSED, labelled `plan:<id>`, and the
operator releases them with `ddflow plan confirm <id> --yes --reason ...`. An agent runs
only the dry run.

---

## 2. The task loop — repeat until the phase is empty

### Controller intake comes before this loop

A **control session** does not take a genuine implementation request through this loop
itself unless the operator explicitly asked for inline work. After pre-file triage, it
creates or selects one item with its phase, needs, write globs, model and other caps, then
follows the adopted `ddflow-delegate` skill (the `delegate` workflow command). Ask for
the item's spawn plan using the skill's caller-tool hint when applicable. Start full
ddflow-managed `run` lanes through configured, supervised, operator-approved templates
and permissions. A native route needs verified nonblocking behavior, either intrinsic
to the call or enabled by its recorded background argument. Use detached fallbacks
only where the skill's launch and credential rules allow them. Report a blocked or
manual outcome and keep the item available for coordination.

Greetings, status-only requests, coordination and read-only explanations are answered in
the control session: they create no item, claim or worker. The controller remains available
for those messages, checks worker status between other steps, and never sits in an
unbounded wait. A **managed worker** receiving an item is already the implementation lane:
it follows this loop for that item, claims only when its brief/plan says to, runs its own
gates, merges and completes its own work. It never applies controller intake recursively,
delegates its item onward or starts a child; depth and child caps remain backstops.

Controllers and workers follow [Reconcile drift before work](#reconcile-drift-before-work)
when intake or recovery identifies a drifted item.

### 2a. Pick work

```sh
ddflow next --phase <NAME>                       # [ddflow_next]
```

- **exit 0** — one or more items are ready. Items in the ready set are *independent*:
  fan them out to parallel subagents if your harness supports it.
- **exit 2** — nothing is actionable. This is a **result, not an error**. Read the
  blocked list: it says whether each item waits on a dependency, on another agent's
  lease, or on a file conflict. Do not invent work.
- **exit 1** — failure: `--phase` names no phase or item. A typo, not an empty queue.

When driving **a phase that depends on work outside it**, `next --phase <NAME>` also
returns a `blocking_deps` list: the ready upstream work that blocks the phase. **Start
those first** — they are outside the phase, so `next --phase` never offers them as
in-phase work, and a lane that ignores them idles. For what is blocked and why, run
`ddflow next --blocked` [`ddflow_next`]: each row names the unmet dependency AND whether
that dep is `leased by <holder>`, `running with no live lease (interrupted)` (recover it
first — nobody is working it) or `open (unclaimed)` (start it first). A dep that is only
`running` with no holder is one **you** must start, not wait for; do not sit on it.


Never take an item that `next` did not offer.

**Model-tier hint (advisory).** An item tagged `tier:fast`, `tier:balanced` or `tier:deep`
shows it beside its title in `next` and in the brief's header; an untagged item shows
nothing. A harness that dispatches a subagent for the item may map it to its own model
choice: `fast` -- a cheap model for mechanical bulk work (renames, format sweeps, large
mechanical edits); `balanced` -- the everyday model for implementation; `deep` -- a
top-tier model for architecture trade-offs. It is advice only: ignoring it is always
correct, it never changes which reviewers count as independent, which gates run or what
`next` offers, and an unknown value (`tier:foo`) is ignored and noted by `ddflow doctor`.

### 2b. Claim it

```sh
ddflow claim <ID> --globs "<paths this task will write>"   # [ddflow_claim]
```

- **exit 0** — you hold the lease and a git worktree was created. `cd` into it. Work
  ONLY there.
- **exit 3** — refused, and the message names the holder (or, "reserved for <agent>",
  the waiter who is next in line for those files) and lists what you could take instead.
  Re-order, or `ddflow wait --item <ID>` for your place in line (first come, first
  served; a hot file no longer starves its longest waiter). Never `--force` past another
  live agent.

**Keep the claim short.** Claim when you are ready to edit, not when you start reading;
run the gates promptly; and do not sit on file globs while only a slow review or roborev
is pending -- record that gate `partial` (fine for a non-required review gate; a required gate left `partial` still needs a person's acceptance to complete), merge, and read the result later. `heartbeat`,
`release` and `brief` name who waits on you: that is your cue to finish. Releasing globs
before the merge is deliberately not a command: the next agent would edit files whose
unmerged changes then conflict at merge.

Renew during long work of your own (reading, editing): `ddflow heartbeat <ID>` (interval:
`lease.heartbeat_s`). `gate run`, `merge`, `review`, `ci run` and `pins regenerate` renew your
lease themselves while they run, so never write a shell heartbeat loop: it dies at the harness
time limit anyway, and a heartbeat for a finished or released item renews nothing
(`ddflow doctor` lists such loops with their pids).

An inbox message of reason `approval` means an approval or question you filed was settled: do what
it says (re-run the gated command with `--approval ID`, or take another route if denied).

`claim` prints the globs it recorded -- check them. `--globs` takes a comma list, a
JSON array, or several flags; the claim's globs become the item's.

If your task needs to write outside its declared globs, run
`ddflow update <ID> --globs "<every glob, old and new>"` **first**, so the conflict
detector can see it. It REPLACES the list (and moves your lease to it), and prints
anything it dropped.

#### Reconcile drift before work

When `brief`, `claim` or `sync --check` reports drift on selected or paused work,
inspect the recorded lease, worktree and integration base. Preserve existing commits
and local changes. A controller can have the designated worker reconcile its own
claim before editing.

When a live peer holds the lease, send the item and the next sync action to that owner.
Use `ddflow --json wait --lease <HELD-ID> --timeout <seconds>`, with the blocking
item's ID, to observe the release. Keep the structured blocker and wake data with
the recorded lease owner and next action.
The controller owns the follow-up until the holder acknowledges the handoff. The designated
worker takes the next claim. Resume through the wait's token when
available, or recheck at the recorded deadline within the stated retry budget. If the
lease lapses, use `ddflow recover --item <ID>`. If the budget expires without a safe next
action, assign the blocker or surface the exact operator decision.

1. From the item's worktree and under its recorded identity, run `ddflow sync --check <ID>`
   [`ddflow_sync`], then `ddflow sync <ID>` to bring in changes from its recorded base.
   When it reports current, proceed to the evidence check. Preserve local edits in a
   clean checkpoint before syncing, or use `--keep-local` in your worktree to set
   them aside and restore them.
   If a conflict prevents progress, preserve the tree with `ddflow pause <ID> --note <NOTE>`.
   Include the blocker and exact next command in the note and follow the returned
   continuation's owner, deadline and attempt budget.
2. Read the integration base's history and compare its current behavior with the full
   acceptance criteria. When they are all satisfied, record the actual landing and
   verify it against the existing evidence. For a bug, use
   `ddflow bug fixed <BUG> --landed <SHA> --regression-test <TEST>` for an existing fix.
   Link any other redundant task to the landing and retire only that outstanding task
   through its normal disposition, preserving branch evidence.
3. For work that remains, revise the task to match the current scope, or confirm its
   existing scope with evidence and the `fresh:<base-sha>` tag named by `claim`.
   Then resume the normal gates and completion.

**Ports and adapters.** The managed rules live in the adoption service. The driver and
delegation prompt are templates. Their commands use the existing CLI and MCP lifecycle
API. Lease and item state use `LogStore`. Worktrees and sync use `Fs` and `Git`. Pause
continuations use `Clock`, and lease waits reuse the existing bounded wait loop. The
executable example lives in the adoption tests. This guidance adds no runtime ports or
adapters.

### 2c. Run the task pipeline

```sh
ddflow gate status <ID>                          # [ddflow_gate_status]
```

It prints the pipeline, the next gate, and that gate's instruction. The default order is
the ten steps below; `.ddflow/gates.toml` changes it per project.

| # | Gate | Who runs it | How to record |
|---|---|---|---|
| 1 | `research` | you | `ddflow research ...` then `gate record` |
| 2 | `rules` | you | `ddflow brief --item <ID>` |
| 3 | `implement` | you | `gate record <ID> implement --outcome passed` |
| 4 | `rubber_duck` | a reviewer model (different family preferred) | `gate record ... --model <reviewer model>` |
| 5 | `critic` | a critic (different family preferred) | same |
| 6 | `standards` | tooling | `ddflow gate run <ID> standards`; for roborev: `roborev review <sha>` (an explicit sha, never `HEAD` from a worktree), then `roborev wait --job <job>` (a bare `roborev wait <job>` reads the number as a sha prefix and says "No job found"; job ids are daemon-wide; `roborev show --job <job>` of an unfinished job says "no review found", and `roborev list` is scoped to the cwd's repo and branch), then `gate record ... --reviewed-sha <sha>` |
| 7 | `unit_tests` | tooling | `ddflow gate run <ID> unit_tests` |
| 8 | `bug_hunt` | you | `gate record` + a probe per finding |
| 9 | `dedupe` | you | `gate record` |
| 10 | `merge` | ddflow | `ddflow merge <ID>` |

Four working rules apply across all of them. They are practice, not the four *enforced*
rules (those are defined once, [below](#the-four-enforced-rules); terms are in the
[glossary](#glossary)):

1. **UNAVAILABLE is never a pass.** If a reviewer, endpoint or tool could not run, record
   `--outcome unavailable --reason "<why>"`. Recording it as passed is how an entire
   review silently disappears from a project's history.
2. **Evidence or it did not happen.** Gates in `gates.evidence_required` refuse a bare
   pass. Attach the command, its exit code and its output.
3. **Prefer a reviewer of a different pretraining family than you.** Same-family
   agreement shares priors, so a different family comes first. When none is available, a
   different MODEL of your family also satisfies the gate when `[agent].reviewer_independence`
   is `model` (the default; `family` allows no fallback, `off` demands none), recorded as
   tier `model`. Your own model never counts, and unless the level is `off`,
   `ddflow complete` refuses a review with no tier. Pass `--model`
   on every review so ddflow can tell.
4. **A bug may only change source if a runnable probe demonstrates it**, and that probe
   ships as the regression test in the same commit. Then **revert the fix and watch the
   probe fail** — a probe that passes both ways proves nothing. No probe → record it as
   a `THEORETICAL` finding and change nothing.

Reviewers must be told to **refute, not review**: "find the input that makes this wrong;
if you are uncertain, report nothing." And a majority of reviewers may **kill** a
finding; it may never **promote** one.

Launch independent reviewers **concurrently**, and **wait for every one to report** before
merging: a reviewer that has not reported yet is not a reviewer that found nothing. **No
reviewer sees another's verdict** — each gets the diff, the intent and your research
notes, nothing else. A reviewer shown a prior verdict stops being an independent sample
and becomes a vote on someone else's hypothesis.

**Review rounds are budgeted.** Each later round of one gate finds fewer defects than the
last, so ddflow allows `[review].max_rounds` (default 2) rounds per gate per item, full
and delta alike: round 1 on the finished diff, round 2 for after you fixed a confirmed
HIGH/MEDIUM defect. A third round is refused (exit 3). Settle the rest with `ddflow review
triage` (always allowed) -- a confirmed finding's probe names the test that now passes --
and the triage that settles the last finding records the gate passed on refutation
(flagged in `gate status`); one you cannot settle goes to the operator. `--force --reason "..."` is the operator's
recorded exception; `ddflow config review.max_rounds N [--local]` (0 = unlimited,
`review.on_exceed = "warn"` to warn only) changes the cap. Once a gate has a recorded
review, a plain `ddflow review <ID> --gate G` is a FULL re-review: the item's whole diff plus
the previous findings and your triage of each, so the reviewer checks each fix or probe and
looks for new issues (decision D-gate-economy). `--delta` sends only the commits since the
reviewed head (the output says "delta review of N commits since <sha>", the findings merge
into the gate's record and earlier triage stays), for a diff too large to send twice;
`ddflow config review.delta_default true [--local]` makes every plain re-review a delta
(`--full` then still asks for a full round).

**Tests: the relevant ones while you work, all of them before the merge, always in parallel.**

```sh
ddflow tests --run --item <ID>                   # [ddflow_tests] after EACH change
ddflow tests --failed --item <ID>                # rerun only what failed
ddflow tests --item <ID>                         # only list what the change reaches
```

- **While you work**, run `ddflow tests --run` after each change: it runs the tests your
  diff reaches, derived from the import graph and the changed files (the whole configured
  command where it cannot select for the stack), and answers with only the failures.
  A long run goes on detached; `ddflow tests --show <RUN>` has its result. Run the runner
  directly only when the answer tells you to, or the project sets
  `[test].advise = false`. Do not reason about which tests matter — that is guessing, and
  the derivation is cheaper than being wrong. A regression test you are writing is in the
  set as soon as its file exists.
- **At the gate**, commit first (`git add <paths> && git commit -m "<ID>: ..."`: ci tests the
  committed HEAD), run `ci` -- with `[ci].tests_scope = selected` (default, D-test-economy-r2)
  it runs the pre-push stage on the branch merged with the base, and only the tests the
  change reaches plus the always-run guards; the whole suite when the selector says so --
  then `ddflow gate run <ID> unit_tests`; never record unit_tests from a run of your own.
  Once ci has passed on the clean commit the tree holds, unit_tests is covered by that
  run (the evidence names its scope) or runs only the difference; an edit after ci runs
  ci again. The whole suite is the merge queue's, the cadence's and the phase end's, not
  an item's: a targeted run says your change is fine and nothing about what was already
  broken, and that is where standing breakage surfaces.
  A targeted run also takes the tests that READ a changed file (a doc, a template, a golden, the
  README: `reads <path>` in the evidence; `docs/guide/ci-selection.md`).
- **Always in parallel.** Run pytest with `-n auto` (pytest-xdist) or the project's
  configured worker count; a serial run of a large suite is the slowest step in this
  loop. If `ddflow workflow` says the test command runs on ONE core, fix the command
  before the next gate, or record why serial is deliberate (`-p no:xdist`).

### 2d. Close the task

```sh
cd <worktree> && git add <explicit paths> && git commit -m "<ID>: <what changed>"
ddflow merge <ID>                                # [ddflow_merge]
ddflow complete <ID> --model "<your model>" --sha "<sha>"
ddflow release <ID>
```

**Working branch red.** `ddflow main` (over MCP: the `main` object of `ddflow_status`, i.e. `ddflow_view` with `action=status`) says whether the configured working branch is green, red or
unknown, the last verified sha, the failing tests split into known-red and new, the owner item
and the fix task; `ddflow status` and the brief show it. While it is red, the default
`[merge].when_main_red = promiscuous` lands a merge only when the change's own tests pass
standalone (the source merged with the target; the whole suite too when they cannot be narrowed);
a new failure, a code file no test covers or a run that could not happen holds it. `hold` refuses every merge but the fix, `warn` lands with a
warning, `allow` lands without one. Fix what the refusal names or land the red's fix task first;
loosening the knob is the operator's (`docs/guide/main-state.md`). Known-red ids never make the
branch red.

**Update the README in the same task.** A task that changes what a user or agent sees
(a command, flag, MCP tool, config knob, event kind, gate behaviour, default, refusal
message or documented workflow) edits the README section that describes it, before the
reviewer gates so they see it. If your diff changes code under `[enforce].readme_code_globs`
(default `ddflow/**`) and not `README.md`, `complete`, `ddflow gate status` and `ddflow
brief` all say `README not updated`: name the section you changed, or, for a change with
no visible effect (a refactor, a fix the README never described), record why with
`ddflow gate skip <id> docs --reason "..."`. Test-only and docs-only changes and event-log
commits are never reported. `[enforce].readme_with_code` is `warn` by default; `block`
makes `complete` refuse and `off` silences it.

`complete` exits 3 and lists **every** unmet condition at once. Fix them; reach for
`--force` only with a reason you are willing to see in an audit (it is recorded).

Never `git add -A` — a parallel agent's unrelated file staged into your commit is very
hard to notice and very hard to undo.

**Lead habits (the coordinator, not the subagent).** A lead that re-prints tables, re-lists
items it already listed, or nudges a waiting subagent it will hear from anyway is paying to
grow its own context. The habits: do not repeat a table you printed once; do not re-list the
todo; bound each command to what it must return; and replace a nudge with a wait or a wake-up.
`ddflow wait` and the report template above are how a lead stays bounded without losing the
conversation.

**Check a completion you doubt** (yours, or one you inherit): `ddflow verify <id>` re-derives
what `complete` claimed from the log and git; `ddflow verify --all` ranks every completion by
suspicion. A completion that FAILS goes back with `ddflow verify <id> --reopen`; a task that is
still open but whose work landed is named by `ddflow verify <id>`. `ddflow help verify` has the
rest.

**Record every lane launch** (RS-lane-directive-record). A restart kills harness subagents and wipes
scratch files: right after launching a lane, `ddflow lanes directive <lane> --item ID --text-file <prompt>`
(`--agent-id` the harness agent id, `--brief-path` its brief) keeps the prompt in the log, and
`ddflow handoff` RESUME prints it with the command that resumes the lane under the same identity.
Keep briefs under `.ddflow/local/work/`, not `/tmp`.

**Keep what matters in the work directory** (RS-durable-work-dir). `/tmp` and session scratchpads are
wiped by a restart; `.ddflow/local/work/<lane-or-item>/` is not. `ddflow work path [name]` prints and
creates it (default: your own lane), `ddflow work list` shows each with its size against `[work]
max_bytes`. Put the lane brief, rollback files of bulk record changes, salvage patches and review or
research outputs there (and the conclusions in ddflow records). `spawn --run` writes each lane's brief
there at launch; `ddflow handoff` RISKS names a running lane whose recorded brief is only under `/tmp`
(WORK_ONLY_IN_TMP).

**See what a launched lane said** (RS-lane-io-log). By default, ddflow keeps a redacted, hash-chained,
size-capped log of the prompt, output and exit for each lane it launches. The log lives at
`.ddflow/local/work/<lane>/io.jsonl` and uses the `[lane_io]` settings. After a restart or
`ddflow lanes adopt`, use `ddflow lanes log <lane>` to see the assignment and recent frames within
a token budget. Use `--kind stderr`, `--text <text>` or `--since <seq>` to filter frames, and `--check`
to verify the chain. Frames written by a superseded owner are marked `FENCED`. Use the transcript
reader for harness subagents launched outside ddflow.

**After a restart** (RS-restart-finding). When the machine's boot id changes, `ddflow health` (and the
brief) shows ONE `restarted` finding in place of ten IDLE/ORPHAN_WAIT alarms: when it was seen, the
lanes whose lease predates the boot (they died with it) with the time each lease has left, the
recorded `/tmp` briefs that vanished, and the next call: `ddflow handoff`. CRASHED is not folded: recovery
still needs it. It lasts `[restart] window_s` and names at most `[restart] lanes_max` rows;
`.ddflow/local/restart.json` keeps the previous and the current boot id (the boot marker alone holds
only the current one). Advice only: it starts and stops nothing.

**Resume the lanes a restart left** (RS-session-start-resume). `ddflow brief` and the SessionStart hook
list the lanes a new control session can resume as `RESUME LANES` (`ddflow status` carries one count line): one row per lane
with its class (`RESTARTED_BOOT`, `DEAD_OWNER_ORPHAN`, `LEASE_EXPIRING`, `FINISHED_UNMERGED`,
`DIRTY_TREE`; `PEER_LIVE` is another control session's, read-only), why, the owner epoch, the exact
`ddflow lanes adopt <lane> --epoch N`, the resume command under the same identity and its recorded
directive. `[recovery] session_start` says what to do: `propose` (default) ask the operator ONCE (resume
all, pick, leave), then adopt each lane, start it under the SAME name with your harness's agent tool
(prompt = its directive, heartbeat first); `auto` has ddflow adopt the takeable lanes inside
`[dispatch] resume_per_lane_h` and `actions_max` and record a `lane.resume` event per lane (merges, a
dirty tree and anything outward still ask); `off` prints nothing. `ddflow lanes resume` prints the whole
plan. Never touch a `PEER_LIVE` lane. `docs/ddflow/resume-lanes.md` has the rest.

**Check what a report says was filed** (a coordinator that dispatched filing, an agent ending a
filing run): `ddflow verify-filed <ids> [--phase P --tag wave:N]` or `--manifest FILE` reads the state
back and answers each record OK, MISSING or WRONG (exit 1 = some are not). The id form checks
existence, kind, phase and tags; a record's `needs` is checked only through a manifest. File in the foreground,
one command per call; an agent that stops "waiting on background work" made no claim and `ddflow
lanes` says so unless a live pid is recorded. Quote the check output in the report. `ddflow help
verify-filed` has the manifest format.

### 2e. Capture what you learned

Before you file anything -- a bug, task, lesson, decision, research or memory -- run
`ddflow similar "<the text>"` and look at what is already there. Every add runs the same
check, and one that reads like an existing record is **refused** (exit 3, `refused:
possible duplicate`) with the candidates and the commands that answer it: `--new` (a
different record), `--extends ID` / `--duplicate-of ID` (the same thing) or `--related ID`
(linked both ways). Prefer extending an **open, unclaimed** record -- the text is appended
to it and no new id is made; a record somebody has claimed, or that is closed, gets a new
record linked to it instead. `--check` shows the candidates without writing anything.

A duplicate **bug** is closed only once its original is fixed, and never automatically:
`ddflow bug fixed <ORIGINAL>` lists the open bugs linked to it as duplicates
(`open_duplicates`); close each explicitly -- `ddflow bug duplicate <DUP> --of <ORIGINAL>`
(refused while the original is open or was fixed without a test; it cites the original's
test), its own `bug fixed` with its own test, or `bug invalid` when it was never a bug.

Any bug, any operator correction, any surprise:

```sh
ddflow lesson add --title "<the rule, as one line>" --rule "..." --why "..." --how "..."
ddflow bug found --summary "..." --item <ITEM>                   # files fix-<BUG> in the queue
ddflow bug fixed <BUG> --regression-test "<test that now guards this>"
```

`bug fixed` refuses without a regression test. That refusal is the mechanism that stops
the same bug shipping twice.

A bug is an item in the queue: `bug found` files its fix task `fix-<BUG>` (tagged a bug
fix, on the named item's files, under its phase) so the next free agent claims it before
new features and a feature on the same files waits. Record the bug FIRST, then: a bug
inside your claimed files that blocks your work is fixed in your item -- file it with
`--no-task`; anything else is left to the fix task. `complete fix-<BUG>` refuses while
the bug is open; `complete fix-<BUG> --regression-test <test>` closes it and completes.

### 2f. Check the cadences

```sh
ddflow cadence                                   # [ddflow_cadence]
```

Exit 2 means none due. `complete <phase>` refuses while a phase-counted pass
(architecture review, mutation tests, lessons) is overdue. When one is due, run it and record it with `--ran <name>`.
These are the passes a per-task gate structurally cannot do: integration tests,
architecture review, mutation testing, a duplication sweep across files, lessons
compression.

`ddflow cadence` also lists the weekly-by-default `roadmap_review` and the
`phase_review:<phase>` and `roadmap_full_review` passes when due. Run
`ddflow roadmap review run` for the routine mechanical queue review. For a
read-only review, use `ddflow roadmap review full` for the whole roadmap or
`ddflow roadmap review full --phase <phase>` for one phase, then use
`ddflow roadmap review collect <run>` to gather findings. Proposals wait for
operator approval. `ddflow roadmap review rollback <run>` undoes a run if the
affected items have stayed unchanged.

---

## 3. Phase-level close

When `ddflow next --phase <NAME>` reports no remaining tasks:

```sh
ddflow cadence                                   # run every phase-counted pass that is due,
                                                 # then `cadence --ran <name>` (or record a
                                                 # skip: `--ran <name> --note "skipped: ..."`)
ddflow gate run <NAME> unit_tests                # covered by ci's selected run, or the difference
ddflow gate record <NAME> bug_hunt   --outcome passed --evidence "..."
ddflow gate record <NAME> dedupe     --outcome passed --evidence "..."
ddflow gate record <NAME> live_test  --outcome passed --evidence "<real run output>"
ddflow gate record <NAME> corrections --outcome passed --evidence "..."
ddflow gate record <NAME> docs       --outcome passed --evidence "<docs updated, or: no user-visible change, because ...>"
ddflow complete <NAME> --model "<your model>"
ddflow render                                    # regenerate the human-readable board
```

`live_test` is the one most often skipped and the one most worth keeping: **a green unit
suite and a working feature are different claims.** Run the real thing on a small input
and paste what it printed.

---

## 4. Close the session

**Before ending for any reason** -- tokens running out, compaction, end of turn, a person's
stop -- run `ddflow stop` [ddflow_stop]. Stop means pause: every item you hold is paused, work
committed on the item's branch and never discarded (if a hook refuses the commit, or the tree
is mid-conflict or off its branch, the files stay in the tree and the answer and the next
brief say so), your `--note` shown first to the next agent, tree and branch kept, lease
released, and each row says what the item still owes. **Stop lands nothing**, whatever the
gates say: land finished work yourself before you stop, by the calls
`ddflow gate status <id>` names next (they differ for a branch, a phase and the
pull-request flow). Nothing is forced and nothing is pushed, and only a contested item
stays held, named until `ddflow resolve` settles it. To step away from one item and keep
working,
`ddflow pause <id> --note "<where I stopped, next step>"` [ddflow_pause]. A harness hook calls
`ddflow stop --auto`: the same pause, with a fixed note.

```sh
ddflow stop --note "<where I stopped, next step>"
ddflow session end "$SESSION" --summary "<what shipped>"
ddflow render && ddflow doctor
git add .ddflow/events docs/ddflow && git commit -m "ddflow: session log"
```

**Commit the event log.** It is the source of truth and the only artefact from which the
project can be reconstructed. The index (`.ddflow/index.db`) is gitignored and
disposable on purpose.

---

## Standing rules

- **Claim before you edit.** An unclaimed edit can be destroyed by a parallel agent.
- **One task, one worktree.** Never work in the primary checkout; never switch its
  branch — that swaps files under any live session.
- **Exit codes are the contract:** `0` healthy · `1` real failure · `2` could not run /
  nothing to do · `3` coordination refused. Never treat 2 as 0.
- **A refusal that begins "REFUSED: this project's log has been worked on by ddflow X" is
  the skew guard:** the running one is older than the one that already worked on the
  project's log, and writing could drop what the newer one recorded. Upgrade ddflow-mcp to >= X (in a source checkout: merge main), restart
  the MCP server and retry; reads still work. If you cannot, ask the operator — only if they
  insist, rerun with
  `--allow-older-version --reason "<why>"` [MCP: the `allow_older_version` argument]. It is
  recorded (`skew.overridden`), marks that session's events as written by an older ddflow
  and covers this session only. Never add the flag on your own initiative.
- **Prefer `ddflow brief` over reading the rule and lesson files.** That is what it is
  for, and what keeps a session's opening cost roughly constant as the project grows.
- **Read the project with the viewers, never by scraping `.ddflow/events`.**
  `ddflow task list`, `ddflow phase list`, `ddflow bug list`,
  `ddflow research list` [`ddflow_list` `kind=...`] filter by `--state`,
  `--since` and, where the kind has them, `--phase`, `--tag`, `--owner`, and page with
  `--limit`/`--offset`; `ddflow session list|show`
  [`ddflow_list` `kind=session`] read sessions; `ddflow show <id>` [`ddflow_show`] is one
  whole record; `ddflow history --tail N` [`ddflow_history`] is the event log;
  `ddflow search '<text>'` [`ddflow_list` `kind=search`] looks across everything. They are
  read-only, fold the log for you and take `--json`. `ddflow help viewers` has each one.
- **Before compressing or rewording an instruction file**, run `ddflow pins <file>`
  [ddflow_pins]. A sentence that reads like rationale is often a rule a test asserts; it
  names the suites to re-run afterwards and the text no test holds.
- **Review a project document with `ddflow export <doc>`; never edit a generated file.**
  `ROADMAP.md`, `BUGS.md`, `CHANGELOG.md` and the other exported documents carry a
  `ddflow:generated` header and are regenerated from the log: a hand edit is detected and
  refused (and the pre-commit check names it). Change the source (the log, or a template
  from `ddflow export eject <doc>`), then `ddflow export <doc> --update`. Printing writes
  nothing; `ddflow export` lists what is selected and each document's state.
- If something goes sideways, **stop and re-plan**. Do not keep pushing.

---

## The four enforced rules

<!-- four-enforced-rules:definition -->

This is the one place the four enforced rules are defined (a ratchet test pins that).
Every other document links here; none restates them as a different four. (The driver's "working rules" and the
guide's lists are practice advice, not these.) Terms such as `passed` and `partial` are
in the [glossary](#glossary).

What ddflow guarantees is a record, not a block on every path: an outcome is **never
recorded as `passed` unless it passed**. Each rule below says what the code does and which
recorded exception paths exist. An exception is always an event in the log, never a silent
gap.

### 1. Unavailable is never passed

A tool, endpoint or reviewer that could not run is recorded `unavailable` (or `partial`
when it ran in part), with a reason. `gate record --outcome passed` for something that did
not run is the defect this rule exists to prevent. `[gates].unavailable_is_failure = true`
makes an unavailable gate block like a failure; the default is false, but the outcome is
always kept distinct from a pass.

### 2. Every gate has an outcome

With `[gates].require_outcome = true` (the default) `ddflow complete` refuses while a
pipeline gate has no recorded outcome. The outcomes are `passed`, `failed`, `unavailable`,
`partial`, or `skipped` through `ddflow gate skip <id> <gate> --reason "..."`. Silence is
not a pass.

What settles a gate for completion depends on whether it is **required**
(`[gates].required`, default `implement`, `unit_tests`, `merge`): a required gate must be
`passed`, unless a recorded exception below applies; a non-required gate settles on any
recorded outcome. So the guarantee for a non-required gate is "has an outcome", and for a
required one "passed or a named exception". Neither says the gate passed when it did not.

### 3. Reviewer independence

A reviewer from a **different model family** than the author is preferred. A different
**model** of the author's own family is accepted and recorded as tier `model`. The author's
own model never counts, and a model that no family map recognises establishes nothing.
`[agent].reviewer_independence` sets the level: `family` (a different family only; the
strictest, pinnable by a lock), `model` (the default), `off` (nothing demanded). Pass
`--model` on every review so the tier can be recorded; `ddflow complete` refuses a review
with no tier unless the level is `off`.

### 4. A bug needs a regression test that failed first

`ddflow bug fixed` wants a regression test, and checks it fails on the pre-fix tree and
passes on the fixed one. The close records how it was checked in `regression_verified`:
`verified`, `verified-by-mutation` (a test-only fix, proven by a mutation), `exempt-lint`
(a CI-filed lint bug with no test to write, with the reason), `overridden` (the check was
switched off, with the reason), `not-applicable` (the named regression targets hold no pytest node id, so nothing was run and the gap is recorded as unchecked), or `could-not-run` (no source to run it
against; recorded, and the bug still closes). `could-not-run`, `overridden`, `exempt-lint` and `not-applicable` are real exits, so
the guarantee is that the record says how far the test was proven.

### Recorded exception paths

These are the ways past a rule. Each leaves an event; none is silent.

- **Forced completion.** `ddflow complete --force` completes over unmet conditions and
  records the override. An agent needs a person's approval for it. A failed review and an
  unmerged own branch are not lifted by it. Since 2026-11-29 about 13% of completions were
  forced (34 of 254 at the 2026-12-06 audit), mostly an unavailable or partial
  `unit_tests`; the rate is reported, not hidden.
- **Accepted partial and standing rules.** A person may accept a recorded `partial`
  (`approve.partial`). Standing policy rules (`[approvals].policy`, for example
  `complete_unavailable`, `accept_baseline_red`, `skip_after_unavailable`) answer such an
  act inside a bounded window and record the answer as `policy:<id>`, not a person.
- **A skipped gate.** `gate skip --reason` is allowed (`allow_skip_with_reason`); for a
  required gate it shows as a coverage gap that a recorded exception must still answer.
  The skip and its reason are always recorded; with `skip_followup = "auto"` (the default) it also files a follow-up to re-run the gate, `warn` only reports it and `off` does neither.
- **Chore excusal.** A chore a person approved is judged on the paths it changed and is
  excused the gates it skipped on the record.
- **Deferred whole-suite run.** A `ci`/`unit_tests` partial whose suite is left to the
  scheduled full run is settled while that run is scheduled
  (`[ci].full_suite_interval_s > 0`). A completion path that records which deferred run
  covers it, so it is not counted as a forced completion, is **planned**
  (`GATE-deferred-covered-completion`).
- **Bug closes without a proven test.** `could-not-run`, `overridden`, `exempt-lint` and
  `not-applicable` as listed under rule 4. Since 2026-11-29: 372 bugs fixed, 247 `verified`, 12
  `verified-by-mutation`, 90 `could-not-run`, 18 `overridden`, 5 `exempt-lint`.
- **Passed on refutation.** A gate passes in five ways: a command gate exits 0; an agent
  records `passed` with evidence; a reviewer's review is clean; every finding was
  confirmed and then fixed (`findings_fixed`); or, after the review round cap, every
  remaining finding was triaged **refuted**. The last is flagged `passed_on_refutation`,
  and it is the weakest: the **author of the change triages the findings that decide the
  pass**, so the author's own judgment closes the review. It is always visible
  (`gate status`, and `ddflow gate list --refuted` for the operator's spot-check); a finding
  later re-triaged confirmed turns the gate back to `failed`.

---

## Glossary

Terms ddflow documents use, in one place. The rules they feed are defined once in
[the four enforced rules](#the-four-enforced-rules).

### Work

- **Task**: one unit of work with an id, dependencies (`needs`), write globs and a gate
  pipeline. One agent leases it and works it in its own git worktree.
- **Phase**: a task-like item that groups tasks and has its own pipeline
  (`phase_pipeline`). It completes only when its tasks are done.
- **Umbrella**: any item with work beneath it, a phase or a task split into sub-tasks.
  `ddflow complete` refuses an umbrella while its children are open.

### Who works

- **Session**: one run of a coding agent in a harness, from connect to `ddflow stop`.
- **Lane**: a named stream of work run by one agent identity (`--agent <name>`); it holds
  leases, and its event shard is `.ddflow/events/<name>.jsonl`.
- **Worker**: a managed lane that implements one item and never delegates onward.
- **Control session / coordinator**: the session that selects or files triaged items,
  follows the `ddflow-delegate` plan to start workers, and relays the operator's answers.
  It implements nothing itself by default.

### Gate outcomes

- **passed**: the gate ran and its check held. Evidence is attached where
  `gates.evidence_required` asks.
- **failed**: the gate ran and the check did not hold.
- **unavailable**: the tool, endpoint or reviewer could not run. Never a pass.
- **partial**: it ran in part (for example a baseline-red suite, or a review deferred).
  Not a pass; a person may accept it, and a required gate then settles on that record.
- **skipped**: deliberately not run, through `ddflow gate skip --reason`. The reason is
  recorded, and under the default `skip_followup = "auto"` a follow-up is filed.
- **passed on refutation**: a pass recorded after the review round cap because every
  remaining finding was triaged refuted by the author. Flagged and listed for the
  operator's spot-check; see the exception paths in the enforced-rules section.
<!-- ddflow:end drivers/implement-phase -->
