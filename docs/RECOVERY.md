# Recovery runbook

Written for the person at the terminal at 2 a.m. Every procedure starts with an
inspection and ends with a decision, because the one irreversible mistake available here
is deleting a worktree that held the only copy of something.

**The rule underneath all of it:** the event log (`.ddflow/events/*.jsonl`) is the only
thing that must survive. Everything else — the index, the boards, the worktrees — is
either derived or replaceable.

---

## First response, always

```sh
ddflow doctor          # integrity, cycles, unknown deps, orphaned trees, stale index
ddflow recover         # what a crash left behind, and what is in it
```

`doctor` exits 1 if it found a problem, `recover` exits 2 if there is nothing to recover.

---

## 1. An agent crashed mid-task

**Symptom.** An item sits `running`, or a lease expired, or a worktree exists with no
owner.

```console
$ ddflow recover
1 recoverable situation(s); 1 may contain work:

!! P2.T3  [expired_lease]  was: agent-hostname-41823
     worktree /srv/proj/.ddflow/worktrees/P2.T3
     INSPECT FIRST — 3 uncommitted file(s), 2 unmerged commit(s).
     `git -C .../P2.T3 diff main` then salvage,
     then `ddflow release P2.T3 --note salvaged`.
```

Entries marked `!!` may contain **uncommitted** work: the tree was measured to hold dirty
files, git **could not measure** it (treat it as holding work), or the item is RUNNING
with nobody on it. ddflow will not touch them. A stalled lease whose tree is clean of
dirty files but whose branch holds unmerged commits is NOT `!!`: `ddflow recover --apply`
releases it automatically (the branch keeps the commits) and it re-enters the ready set.

A recorded worktree directory with no `.git` entry is reported as `not a worktree (no
.git): nothing measured, leave it`. `git -C` such a directory would walk up and answer for
the repository above it, so ddflow measures nothing there (never the parent's uncommitted
files); the directory counts as unknown and is never swept.

**Procedure.**

1. **Look before anything else.** A dirty worktree is *not* automatically unshipped work
   — it is just as often a superseded draft the agent had already replaced.

   ```sh
   git -C <worktree> status
   git -C <worktree> diff <base>          # uncommitted changes
   git -C <worktree> log --oneline <base>..HEAD    # commits not yet merged
   ```

2. **Decide, using the diff and not the status.** Compare the working files against the
   base branch, not against the worktree's own HEAD — the question is "does this contain
   anything `main` does not", and `git diff HEAD` cannot answer it.

3. **If it is real work**, finish it: commit in the worktree, then merge and complete
   normally.

   ```sh
   git -C <worktree> add <explicit paths> && git -C <worktree> commit -m "P2.T3: salvaged"
   ddflow release P2.T3 --note "salvaged 3 files"
   ddflow claim P2.T3                    # adopts the SAME worktree; no second tree
   ddflow merge P2.T3 && ddflow complete P2.T3 --model "<your model>"
   ```

4. **If it is genuinely nothing**, release and remove:

   ```sh
   ddflow release P2.T3 --note "inspected: superseded draft, discarded"
   git worktree remove <worktree>
   ```

**Bulk case.** `ddflow recover --apply` expires every leased tree whose worktree holds no
**uncommitted** files — including one whose branch still holds unmerged commits, which stay
on the branch and resume when the item is next claimed. A tree with dirty files, a tree
git could not measure, or a RUNNING item nobody holds is left for you (`!!`), whatever the
configured policy — the knob controls convenience, never safety. The `[health]` watchdog
defaults `mode_stalled` and `mode_crashed` to `apply`, so a stalled or crashed lane's
lease is auto-expired and `ddflow recover` can pick its work up; the other finding kinds
keep `propose` (report-only).

### A clean pause is a continuation, not a terminal state

`ddflow dispatch` includes the shared orchestrator monitor's bounded actions. A clean paused
item is `resume`, not an anonymous new fill; an unclean paused checkpoint is budgeted `recover`
so repeated re-claims spend the same per-item attempts. Each action has a stable `id`, explicit `kind`,
`state`, non-null `blocker`, `owner`, `deadline_at`, `attempt_budget` and exact CLI/MCP
`next_call`. Its `agent_action` gives a remote or filesystem-less MCP caller a native claim plus
the scoped `implement` prompt for its local coding agent; it is an instruction to run normal
gates, not evidence that a gate passed.

```console
$ ddflow dispatch
resume P2.T3 [owner lane-a; deadline <epoch>; budget 2]: ddflow claim P2.T3
```

The shared `implement` prompt consumes those actions every iteration, and the optional
`[dispatch].nudge` hook surfaces resume/question rows even when no launch-template worker can
be started. `ddflow pause` and `ddflow stop` return the same continuation in each paused row.
An existing person approval instead becomes `question` / `waiting_operator`, carrying the exact
approval id, digest, expiry and chat question; it is never auto-consumed. An expired approval no
longer counts as pending, so the item resumes and the ordinary refusal route decides whether a
new request is required. Independent actions do not stop behind that question.

The reuse of existing knobs is deliberate. `lease.ttl_s` bounds every handoff deadline;
`dispatch.actions_max` bounds autonomous work per pass but never slices away pending person
questions; `dispatch.resume_per_lane_h` bounds per-item resume attempts within
`recovery.window_s`; `agent.ask_ttl_s` bounds person questions. Remaining budget is derived
from actual pause/expiry-to-acquire events in the existing ledger (a plan never writes an
attempt), so it decreases until `operator_unavailable`, rather than resetting on each poll.
Set the knobs through the normal config file, `ddflow config KEY VALUE [--local]`, matching
environment variable, or MCP `ddflow_configure` route. With an action or resume budget of zero,
a named item becomes `operator_unavailable` with an exact manual operation instead of starting
an invisible retry loop; nudge falls through to independent work, or renders that manual
question when none exists. Item/phase scope filters scheduler candidates before the ready cap
cut. Recovery never touches a live peer claim and never forces a gate to make an item look
actionable. Dead gate PIDs still follow `recover --all --plan` / `--apply`, which records
`unavailable` rather than passing them.

**Upgrade:** no new knob, event or stored-state migration is needed. Install the feature-update
fragment through the ordinary upgrade path, refresh the adopted `implement` prompt if the
project keeps one, and reconnect an older MCP server. Offline agents can use the same dispatch
JSON and agent-action envelope without network access or a long-lived daemon.

---

## 2. A lease is stuck and the holder is definitely gone

ddflow refuses to steal, by design. Override deliberately:

```sh
ddflow recover --item P2.T3        # confirm what is in the tree FIRST
ddflow release P2.T3 --note "holder confirmed dead: host rebooted 03:14"
ddflow claim   P2.T3               # or: ddflow claim P2.T3 --force
```

The `--note` lands in the event log. Six months later that sentence is the only record of
why a claim was broken.

---

## 3. The whole machine died mid-session

Nothing special is required. The log is `fsync`ed on every append, so the last successful
append is durable, and an interrupted one leaves a torn final line that readers skip and
`doctor` reports.

```sh
ddflow doctor          # reports "N unparseable line(s) — likely a torn append"
ddflow rebuild         # re-derive the index; the torn line is ignored
ddflow recover         # then work through §1 for each tree
```

A torn line loses at most the one event being written when power failed. It cannot
corrupt earlier events, because appends never rewrite existing bytes.

---

## 4. The index is corrupt, or you upgraded ddflow

The index is disposable. This is never a data-loss event.

```sh
rm -f .ddflow/index.db*
ddflow rebuild
```

The index needs no migration: the schema version is part of the staleness check, so an
upgraded ddflow rebuilds it automatically on first read. The *project* (the log, config and
ddflow's own files) does have an upgrade path: `ddflow upgrade --plan` shows what a newer ddflow
would change and `ddflow upgrade --apply` does it after a backup (undo: `ddflow upgrade
--restore`).

**Upgrade note (index files).** The index file name (`index.db-<key>`) is keyed on
`SCHEMA`/`FOLD_REV`, not on a hash of the ddflow source, so an edit or a patch upgrade does not
rebuild it. At most `DDFLOW_INDEX_MAX_FILES` (3) files and `DDFLOW_INDEX_MAX_MB` (2048) MB are
kept, oldest first; older ones from earlier releases are deleted on the next rebuild, never
trusted. `DDFLOW_INDEX_GC=0` turns the cap off; `DDFLOW_INDEX_KEY=source` restores the
source-hash key. Code whose fold is not the one `FOLD_REV` was declared for (an edit under
`ddflow/core/` that is not recorded yet) uses that key by itself: it neither reads nor publishes
the index others use. Record the edit with `scripts/ci/fold-rev accept` when an index would hold
the same, or `scripts/ci/fold-rev new` when it would not.
Rollback: delete `.ddflow/index.db*`. Reading never writes to an index, needs no write access to
its folder and leaves no `-wal` or `-shm` file; one that lies there belongs to an older ddflow. The small
`index.db-<key>-signatures` beside it only saves reading event files again; it may be deleted.

**After the upgrade that brought index schema 13**, restart long-running sessions (MCP servers,
lanes). An older ddflow still running keeps an index of its own and the old 1024 MB cap, so on a
large project it deletes the new index whenever it updates its own, and the next search rebuilds it.

**Leftover temporary files.** A write that was killed half-way leaves a file such as
`.ddflow/local/.read-snapshot-<key>.bin.<12 hex digits>.tmp`. ddflow deletes such a file by itself
when all three hold: its name is one of four that ddflow alone uses there (`read-snapshot`,
`shard-marks`, `lease-live`, `lease-seen`), it is more than 7 days old (more, if
`[log].snapshot_stale_days` is), and the Linux kernel confirms that no program has it open. All of
it can be rebuilt from the log. Elsewhere than on Linux the files stay; deleting one by hand is safe
once no ddflow is running. The operator approved exactly this rule (Qd37f301c7a); a wider one needs
a new answer.

---

## 5. Two branches diverged, or a merge brought duplicate events

Nothing to do. Event ids are content addresses, so the union of two logs deduplicates
itself, and the `(lamport, agent, id)` ordering is total and deterministic.

```sh
git merge <other-branch>      # shard files rarely conflict; each agent owns one
ddflow rebuild
ddflow doctor
```

**If a shard file *does* conflict** (only possible if two machines shared one agent id):
resolve by **keeping both sides' lines** — the file is append-only, order within it is
recoverable from the Lamport field, and duplicates are removed on read.

```sh
git checkout --theirs .ddflow/events/<shard>.jsonl   # then re-add yours:
git show :2:.ddflow/events/<shard>.jsonl >> .ddflow/events/<shard>.jsonl
sort -u .ddflow/events/<shard>.jsonl -o .ddflow/events/<shard>.jsonl
ddflow doctor
```

To prevent it recurring, give each machine a distinct agent id (`--agent`, or
`[agent].id` in `.ddflow/config.toml`).

---

## 6. Someone hand-edited the log

```console
$ ddflow doctor
  PROBLEM: e7a3f… : content does not match its address (edited after the fact?)
```

The event's id is the hash of its body, so any edit is detectable. There is no automatic
repair, because guessing at the original content would be worse than the edit.

- If the edit was a mistake, restore that shard from git history:
  `git checkout HEAD~1 -- .ddflow/events/<shard>.jsonl`
- If the change was intended, express it as a **new event** instead. The log is
  append-only; a correction is a later event, never a rewrite. This is the same discipline
  the ledger domain calls a compensating entry.

---

## 7. Everything is gone except the log

This is the case the whole design is for.

```sh
mkdir recovered && cd recovered && git init
mkdir -p .ddflow && cp -r /backup/events .ddflow/events
ddflow rebuild
ddflow replay --out ./recovery-kit
```

You get:

| File | Contents |
|---|---|
| `RECONSTRUCTION.md` | Every operator prompt in order, every research verdict, every lesson, the queue's shape, and every rejected approach **with the measurement that killed it** |
| `QUEUE.md` | The work queue as it stood |
| `LESSONS.md` | Everything learned |

Hand `RECONSTRUCTION.md` to a coding agent with an empty repository and ask it to work
through the instructions in order.

**What this does and does not claim.** It reproduces the *decisions*, not the bytes.
Model outputs are not deterministic, so the rebuilt source will differ. What it carries
is every input that produced the original — including the operator's stated *reasons* for
constraints, which is the part that normally exists only in someone's memory.

If the original repository still exists, check the log still describes it:

```sh
ddflow replay --verify     # every recorded commit sha must still resolve
```

A sha that does not resolve is not necessarily corruption — a rebased or squashed branch
loses shas legitimately — so it reports rather than fails.

---

## 8. Worktrees exist that nothing claims

```console
$ ddflow doctor
  note: worktree /srv/proj/.ddflow/worktrees/P1.T9 exists but no item claims it
```

Usually left by a removed item or a `--force` release. Inspect as in §1, then:

```sh
git worktree remove <path>        # refuses if dirty or ahead
git worktree prune
```

---

## What never to do

- **Never `git checkout` / `git switch` in the primary checkout while agents are live.**
  It swaps files underneath them. ddflow merges *from* the primary without a checkout,
  and refuses if the primary is on the wrong branch rather than switching it for you.
- **Never `git add -A` in a shared tree.** A parallel agent's unrelated file in your
  commit is very hard to notice and very hard to undo.
- **Never delete a worktree you have not diffed against the base branch.**
- **Never hand-edit `.ddflow/events/`.** Append a correcting event instead.
- **Never treat exit 2 as exit 0.** "Could not run" is not "fine".

---

## The MCP session ended and nothing said why

**Symptom.** A tool call returns nothing. The client reports a closed stream. The server
process has exited **zero**, its stderr is empty, and the log shows the previous call
succeeding normally.

**Cause, almost always.** A child process took the server's stdin. ddflow speaks MCP
over stdio — the JSON-RPC session *is* the process's stdin and stdout — so any child
spawned without an explicit `stdin=` inherits that pipe. A child that reads stdin eats
the protocol bytes; one that closes it ends the session.

Inside ddflow this cannot happen any more: every subprocess goes through `proc.run`,
which detaches stdin, and `tests/test_stdio_safety.py` fails the suite if a module
reaches for the stdlib directly. What remains is **your own gate commands**:

```toml
[gate.unit_tests]
command = "pytest"           # fine
command = "make test"        # fine
command = "npm test"         # fine unless a script prompts
```

A command that *prompts* — a migration asking for confirmation, a linter offering to
fix, anything that reads a TTY — is the hazard. ddflow hands it an empty stdin, so it
will see EOF rather than hang; but a command whose behaviour on EOF is to wait anyway
will hold the gate until `timeout_s`.

**Diagnosis.** Run the gate command yourself with stdin closed:

```sh
ddflow gate run <id> unit_tests < /dev/null
```

If that hangs, the command is the problem, not ddflow. Add `--yes`/`--ci`/
`--non-interactive`, or set `[gate.unit_tests].timeout_s` low enough that a stuck gate
reports rather than parks.

**If the session has already ended:** nothing is lost. The event log is on disk and
every completed call is in it — restart the server and run `ddflow doctor`.
