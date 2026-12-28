# Architecture

## The one decision everything else follows from

> **The append-only event log is the source of truth. Everything else is a projection
> that can be deleted and re-derived.**

```
      .ddflow/events/<agent>.jsonl          ← committed, append-only, one file per agent
                   │
              fold() — pure, deterministic
                   │
     ┌─────────────┼──────────────┬────────────────────┐
     ▼             ▼              ▼                    ▼
  State        index.db      docs/ddflow/*.md    RECONSTRUCTION.md
 (in memory)  (gitignored)    (generated)          (generated)
```

Four properties fall out of that inversion, none of which needed to be engineered
separately:

| Property | Why it is free |
|---|---|
| **Merge without conflict** | Each agent appends to its own file. Two branches touch two files. Measured: a real two-branch merge resolves clean, no conflicts ([R2](RESEARCH.md)). |
| **Crash recovery** | State is never *written*, only folded. There is no half-updated record to repair; the last event about an item says exactly where it stopped. |
| **Reconstruction from logs** | Operator prompts are events. Replaying the log replays the decision history. |
| **Tamper-evidence** | Event ids are content addresses. Editing an event changes its id and orphans every reference to it; `ddflow doctor` detects it. |

The cost is that there is no human-editable surface. That is deliberate. The project this
was extracted from used markdown as its source of truth and needed a dedicated audit
script to reconcile checkbox state against git history — which, when first run, found
~170 of 269 unchecked items had in fact shipped. Markdown that is simultaneously a human
document and a machine record drifts, because humans edit prose and machines edit
structure and neither notices the other. Here the markdown is generated and stamped
`GENERATED`, and a stale view is repaired by regenerating it rather than reconciling it.

## Ordering

Events carry a **Lamport counter**; the total order is `(lamport, agent, id)` (`Event.sort_key` in `ddflow/core/events.py`).

- Lamport gives causality: an event written after observing yours sorts after yours.
- `agent` then `id` break ties deterministically, so two machines folding the
  same set of events get the same answer.
- Wall-clock `ts` is recorded for humans and is **explicitly not the sort key** — clock
  skew between machines sharing one NFS checkout would otherwise reorder history.

The clock is the highest Lamport value of any event of any shard — not a shard's last
line, which two clones under one agent id break (a merged shard can read `1, 2, 3, 4, 2`).
An append stays O(shards) because each clone remembers, per shard, its size, modification
time, highest Lamport value and version-stamp events (`.ddflow/local/shardmeta/`, derived,
never committed), trusts a record only while the shard is byte-for-byte the size and age it
recorded, and re-reads just a shard that changed. See *Log scale* below.

## Log scale

The log is append-only and the only source of truth, so every optimisation below is a cache
or a smaller encoding of it, and each is pinned by a test that its fold equals the
unoptimised path's.

- **Renewals are coalesced.** A heartbeat closer than `[lease].renew_log_min_s` to the
  lease's last *written* renewal is acknowledged and not recorded: renewals were 43% of a
  real log's events. The window in force is never wider than `heartbeat_s` or `grace_s`, so
  the expiry another clone computes is early by less than the slack the lease already allows
  (the fold keeps only the newest renewal, and `_late_renewal` widens a window from it, so
  the same bound applies there). A claim, a re-claim and anything that changes the worktree,
  branch, globs or resources is always written (`services/logcoalesce.py`).
- **Renewals are throttled to one per `[lease].renew_log_local_s` (600 s) per lane.** The
  heartbeats in between are kept in the uncommitted `.ddflow/local/lease-live` file and
  overlaid on this clone's own leases by `leaseclock.localize`, so `lanes`, expiry and takeover
  here see the newest heartbeat; a file that cannot be written makes the heartbeat write its
  event. Another clone sees the last written renewal, at most a third of the TTL behind.
  Old runs are compacted once, reversibly, by `python -m ddflow.services.logcompact`
  (`plan`, `apply --yes`, `restore ARCHIVE`): the last renewal of each run of one lease's
  plain renewals becomes a summary (`compacted: {count, ...}`), the rest and the summary's
  original line go to `.ddflow/archive/lease-renewed-<stamp>.jsonl`, and the lease state of the
  compacted log is proven equal first. A clone that had seen a rewritten shard reports it as
  lost events until `ddflow doctor --accept-lost-events`.
  `renew_log_min_s = 0` still writes every heartbeat, whatever the local window. Ports and
  adapters: no new port. The liveness file is a `LocalStore` document (the same infra store the
  lease-seen ledger uses), the compaction reuses `adapters.clock`, `adapters.digest`,
  `infra.fsio` and `EventLog`; the planner is pure.
- **Large gate evidence lives out of line (opt-in, `[log].evidence_blobs`).** A value under a `[log].evidence_blob_keys` key
  of at least `evidence_blob_min_bytes` is stored once under `.ddflow/blobs/<aa>/<sha256>.json`
  and the event keeps `{"$blob": "sha256:…", "bytes": n}`. The event id hashes the reference
  and the reference names the content, so tamper-evidence is unchanged. Readers that need
  the value call `services.logblobs.full`; a blob that is missing or does not hash to its
  address reads as `Unavailable` (a non-empty marker, never an empty value) and `ddflow
  doctor` reports it. Blobs are committed with the shards. The log records the
  `evidence-blobs` capability, so an older ddflow is refused the gate events it could not
  keep consistent. All file I/O is in `infra/blobstore.py`, the seam a different store plugs in.
  The keys that may move are `[log].evidence_blob_keys` (by default the findings, the output
  tail and the selected-tests list; `reviewed_paths`, `ci_scope`, `note` and `baseline` once
  `show` reads them back too). Every reader of a
  recorded gate's evidence reads such a key through `logblobs.full` (the whole evidence) or
  `logblobs.value` (one key, no other blob read); a reader of a key never added to the list may
  read the value directly. `tests/test_evidence_reader_parity.py` has one test per reader and a
  guard that fails on a new bare read of `ci_scope`, `baseline` or `reviewed_paths`. Existing
  events are never rewritten (the event id hashes the body, and a shard is shared by every
  clone), so turning the knob on shrinks the log from then on, not what is already in it.
- **One read and one fold per command** is the target, not yet true of every verb.
  `tests/perf/verb_counters_baseline.toml` has what each one costs in reads, folds and planner
  runs; the rows only go down, and `tests/perf/test_verb_counters.py` fails a verb that costs
  more. `services/perfcounters.py` counts one command line in a fresh interpreter.
- **Measured.** `scripts/logbench.py` times the commands on a copied or generated
  (`services/logfixture.py`) log.

## Concurrency

Two mechanisms, deliberately at different layers.

**`flock` protects the log.** Appends are serialised by an exclusive lock on one file,
then `fsync`ed. POSIX `O_APPEND` atomicity is *not* relied on: NFS has no append
operation, so the client does seek-then-write and two appends can interleave. The lock
file is never atomically replaced — renaming over a lock puts two holders on two inodes,
each believing it is exclusive.

**Leases coordinate agents.** A lease is an *event with an expiry*, not a lock file. A
lock file must be deleted by its holder, so a killed holder leaves one nobody can safely
remove; a lease simply stops being renewed, and expiry is then a fact any observer can
compute. Acquisition is check-then-act and therefore runs inside a transaction that
spans both halves — without which two agents both read "free" and both claim. (The
stress test found the same class one level up: `acquire` did not refuse an *already
finished* item, so an agent with a stale snapshot re-did completed work — 50 claims for
32 tasks. See [R6](RESEARCH.md).)

**Expiry never steals.** `lease.reclaim_policy` defaults to `report`, because a crashed
agent's worktree is sometimes irreplaceable and sometimes a superseded draft, and nothing
in the metadata tells them apart — only a diff does ([R5](RESEARCH.md)). `ddflow
recover` measures each tree and prints the exact `git diff` to run. It never deletes.

**Bounded expiry keeps its layers.** `core/handlers/recovery.py` folds one
`recovery.resumed` per exact lease identity; it stores timestamps, not health or a
completed item. `services/recovery.py` attaches this attempt to the actual matching
`lease.expired` transition in its own validated log decision transaction, after the
expiry path rechecks the exact claim/tree fence. One shared event read per guard
evaluation supplies its per-item progress index and deadline checks. Only a real gate
verdict, merge or branch sync counts as post-attempt progress; `gate.unavailable` is not
such a verdict, including when emitted by this recovery sweep, and never proves health.
Cap exhaustion
returns an operator action
with a resumer, next call, review deadline and zero automatic retries, rather than
silently expiring or leaving work in limbo. Undated evidence instead gives only that
item the same bounded review action; unrelated dated recovery continues. The global
breaker reads a supplied event log, or the existing repository log without writing a
snapshot when a caller supplies only the repository and configuration.

**Ports and layers.** The existing clock protocol in `adapters/clock.py`, with its shipped default,
is reused at guard, stop-review, and resume-record boundaries. Those entry points accept an
optional protocol clock; pure guard evaluation also accepts a resolved `now`. Defaults are
unchanged, and tests inject the shipped fake in `adapters/fakes/clock.py` rather than
relying on a host-time read or replacing an interface. The reporting entry point accepts
that optional clock for Python embedding, so triage, stop/operator decisions and resume
writes use one chosen epoch instead of independently resolving the default at each step.
`core/clock.py` normalizes timestamp
text. Pure attempt folding lives in `core/handlers/recovery.py` and is registered through
`core/model_handlers.py`; central model dispatch consumes that registry. Services implement
recovery policy with the existing lease/worktree primitives and event-log I/O boundary.
Reporting reuses the same policy for CLI and MCP. No new port, provider, endpoint or harness-specific
dependency was introduced.
Verified decision snapshots carry merged resume/legacy-expiry evidence outside the append
transaction; cap evaluation reuses that map instead of refolding under the lock. Both
reporting plan/apply surfaces return the same structured operator decisions, and plain
apply reports caught safe-step failures rather than exit 0. Its triage disables only
stale-backlog diversion, preserving literal expiry. Resume recording also deduplicates
existing legacy expiries without moving an old attempt's deadline. The API layer supplies the
same guarded plan/apply behavior to CLI and MCP callers. An apply skips shown-only rows
without another guard read. Safe effects cache parsed evidence by log mark and invalidate
it on appends, but recompute grace/window verdicts with current time on every check.

Coordination refusal and mid-pass stopping carry structured `paused` and `stop_reason`
fields through reporting; flock contention also has `coordination="flock_busy"` in its
row. These are refusal outcomes, not a falsely successful empty apply. Whole-pass status
carries those fields even with no safe-action rows. Gone-orphan cleanup is the last guarded
effect in the same recovery lock and runs only when safe recovery completes unpaused;
contention or a mid-pass stop therefore cannot append `worktree.removed`. Deliberate
stale/fenced no-ops remain distinct from actual safe-step failures. A post-expiry
bookkeeping or cleanup failure keeps `applied=true` while failing the command; a committed
expiry is not silently rewritten as unapplied when those later operations fail. Its separate
`cleanup_error` is not a global pause, and a blocker still prevents all cleanup effects. Ordinary and legacy expiry paths decide freshness
before the transition, so an idempotent retry cannot advance an older attempt's deadline.

## Dependencies are inherited

`needs` is declared on an item; readiness is evaluated over an item **and all its
ancestors**. This is not a convenience — it is what makes the two-level model mean
anything. A phase is never claimed, because phases complete when their tasks do, so a
phase-level dependency that governs only the phase item governs nothing an agent picks
up. `schedule.inherited_deps` returns `(owner, dep)` pairs so a refusal can say where
the dependency came from; an operator told only "P2.T1 needs P1" goes looking for a
declaration that is not written there.

One dependency is deliberately *not* inherited: one pointing into the item's own
subtree. An umbrella that declares a dependency on its own child would make that child
wait for itself, and a plan typo would become a permanent hang. Beneath an umbrella such
a dependency is satisfied by running, not by waiting.

`plan_blocker` — umbrella, cycle, dependencies — is shared by the scheduler and by
`lease.acquire`. They disagreed for months: `next` withheld an item on its dependencies
and `claim` granted it a worktree a second later, so choosing work by id rather than by
asking bypassed the graph entirely. The lease layer still asks the conflict question
itself, unconditionally, because refusing an overlapping claim is a safety property
rather than a scheduling preference and must not be switchable off by
`schedule.ready_policy`.

## Conflict detection

Two agents are prevented from editing one file by *declared globs*, compared with a
deliberately over-eager overlap test. A false positive costs one unnecessary re-order; a
false negative costs two agents editing one file and one of them silently losing a day.
The asymmetry is not close, so the comparison errs toward "yes".

A refusal always names what the refused agent could take **instead**. That is the
difference between a blocked agent and a re-ordered one, and it is why `claim` returns
exit 3 with alternatives rather than simply failing.

## The gate pipeline

A gate is one checkpoint with one outcome. Two kinds:

- **Command gates** have a shell command; the exit code decides.
- **Agent gates** are judgement an LLM performs; ddflow demands the evidence and records
  the answer.

Agent gates are where a workflow rots, because "I reviewed it" costs nothing to say.
Three mechanisms push back:

1. **`unavailable` is a first-class outcome.** A reviewer whose endpoint was down
   approved nothing. It gets its own outcome, its own exit code (2), and appears in the
   completion report as a coverage gap. Collapsing it into either pass or fail is how an
   entire review silently disappears — and the inverse error is just as bad: the first
   implementation here classified a *missing binary* (exit 127) as `failed`, so a linter
   nobody installed looked like a linter reporting problems.
2. **Evidence is required** for gates listed in `gates.evidence_required`. A record with
   no command, no exit code and no output digest is rejected at the API boundary.
3. **Reviewer family is checked, and an unclassified reviewer proves nothing.**
   Same-family reviewers share the author's blind spots, so their agreement is not
   independent evidence — it measures shared priors. `complete` refuses unless at least
   one reviewer came from a different pretraining family. `config.family_for` returns
   `""` for a model it does not recognise, and that is load-bearing: the two former
   implementations returned a non-empty stand-in (one the model's own name, one the
   literal string "unknown"), both of which compared unequal to every real family — so
   a reviewer recorded with no model at all *established* independence. A check built to
   refuse unverified independence must not be satisfiable by the absence of information.
4. **Silence is not an outcome.** With `gates.require_outcome` (default on), every gate
   in the pipeline must carry some outcome before an item completes. Without it,
   `gates.required` held three of ten steps and the other seven could be omitted with no
   trace — which is the same failure as (1), one level up: not a wrong answer, an absent
   one read as a good one. `gate skip --reason` is the auditable way past a step, and it
   names the single step rather than overriding all of them.
5. **A requirement that names nothing is an error.** `gates.required` is enforced by
   intersecting it with the item's pipeline, so naming a gate no pipeline lists made the
   requirement *disappear* instead of raising. `gates.inert_requirements` reports it and
   `complete` refuses — the vacuous-truth class aimed squarely at the anti-vacuous-pass
   mechanism.

## Layers

One ranking, stated once: **`surfaces > api > views > services > infra > config > core >
adapters`** — a module may import only from layers below it. `core` is not at the bottom
because it is **pure**: it is handed its knobs, not read them (the `core -> config`
imports still in the tree are a shrink-only ratchet, below). `ddflow.adapters` *is* the
bottom: every layer may import it (`core` uses only our own adapters), and it imports no
other ddflow layer.

This package has been bitten three times by a rule that existed only in prose — two
`family_of` implementations, three TOML overlay loaders, and `mcp_server` reaching into
`cli` — so the ranking is enforced, and enforced **once**: `.importlinter`'s `layers`
contract is the single source, and `tests/test_layering.py` walks the AST against the
*same* ranking, not a second one. Each contract is a RATCHET (D-unify 4): its
`ignore_imports` holds only the imports that break the ranking today — 8 `core ->
config`, 2 `services -> views`, and the 9 `surfaces` entries of `surfaces-through-api`
(8 reach `infra` directly, 1 reaches `services.adopt`) — and an entry may only be removed,
never added. The counts are exactly the entries of
`tests/guard_baselines/importlinter-layers.toml` and `importlinter-surfaces-through-api/`,
so the document and the ratchet name the same list.

```
surfaces/   cli.py, mcp/, registry/,   argparse and JSON-RPC. No policy. A command is
            declared/, parsers/, tools/,   DATA (registry.Command); both surfaces are
            records/, mcp_protocol.py    generated from it.
api/        lifecycle/, knowledge/,        the application layer: ONE typed entry
            reporting/, items/,          point per operation. Both surfaces call it.
            gates/, records/
views/      human.py, markdown/            one renderer per result kind. ABOVE
                                           services: a renderer reads service results; a
                                           service returns an Outcome, not a view.
services/   gates/, guidance/,             the domain. Every operation returns an
            searchcore/, leases/,        Outcome. Nothing here prints.
            cmdrunner.py, ticks.py
infra/      git.py, proc.py, fsio.py,      disk, git, sqlite, subprocess, containers,
            log/, worktree/,           TOML, machine-local state.
            tomlcfg.py, localstore.py
config/     config_sections/               read by every layer; imports none of them.
                                           Above `core`: core is handed its knobs.
completion_fast.py   the shell-completion entry point (`python -m ddflow.completion_fast`).
core/       events.py, model.py,           PURE. No disk, no network, no subprocess.
            handlers/, defs.py, clock.py,
            graph.py, globs.py, redact/
adapters/   ports.py, registry.py,         one module per family: port (Protocol) and
            fakes/, <family>.py            default adapter, the one Registry[T], shipped
                                           fakes. The BOTTOM layer (below).
```


**`core` is pure, and that is load-bearing.** `fold`, the scheduler, the loop detectors
and the `Event` record itself have no I/O, which is why every readiness, gating and
recovery rule is testable without a fixture. The first run of the layering test found
`core.model` importing `infra.events` — for the `Event` dataclass alone. That single
import inverted the dependency the purity rests on, and nobody would have noticed until
a test needed a temp directory to check an arithmetic rule. The fix split the two things
`events.py` had been conflating all along: **`core.events` is the record** (a value, with
a content-addressed id) and **`infra.log` is the store** (append-only, flock-serialised,
per-agent shards).

It also found `infra.container` importing `services.review` to discover reviewer URLs
for its warnings. `infra` owns the container primitives and has no business knowing
reviewers exist; the caller passes them in.

`services` and `views` are stacked rather than declared peers: `views` sits above
`services`, because a renderer reads service results and a service returns an `Outcome`
and does not render. Two imports still cross that line (`services.enforce` and
`services.sessions` import `views.markdown`) and sit in the layers ratchet, shrinking
until each receives a renderer handed in — an exemption list that grows is how a peer
declaration first hid the dependency graph that this ranking exists to expose.

## Adapter model

Every outside dependency (a subprocess, git, a file, a forge, a model endpoint) is reached
through a **port** (a `typing.Protocol`) so it can be swapped or faked: one default adapter
(beside the port once its home has moved in), a shipped fake, and one set of conformance
cases that runs against both (the few ports still without a fake are a baseline that only
shrinks).
`ddflow.adapters` is the BOTTOM layer: every layer may import it, it imports no other.
`core` uses only our own adapters, so it sits under `core` (`.importlinter` `layers`), and the
one `Registry[T]` lives in `ddflow/adapters/registry.py` (`core/registry.py` re-exports it).

Each family is its own files, so adding one edits no shared file: the pattern, the
add-a-port steps and one page per family are in [docs/ddflow/adapters/](ddflow/adapters/README.md)
(D-adapters-answers, -2, -3; pinned by `tests/test_ports_contract.py` and
`tests/test_adapter_modularity.py`).

## Module map
|---|---|
| `core/events.py` | the `Event` record, Lamport stamp, content-addressed id |
| `core/model.py` | domain types and `fold` — pure, no I/O |
| `core/schedule/` | readiness, inherited dependencies, glob conflicts, cycles |
| `core/progress/` | work aggregation and the six loop detectors |
| `core/flow.py` | branching model (trunk / gitflow), merge targets, stacking, SemVer and Conventional Commits — pure |
| `infra/log/` | the append-only log: `flock`, `fsync`, per-agent shards |
| `infra/worktree/` | git worktree lifecycle, safe merge (into a branch nobody has checked out, via a throwaway tree), push, tags |
| `infra/forge.py` | pull/merge requests through `gh` / `glab` — no token, no HTTP; `ForgeUnavailable` kept apart from a refusal |
| `infra/proc.py` | every subprocess, with stdin detached — see below |
| `infra/store/` | SQLite projection + BM25 retrieval (disposable) |
| `infra/container.py` | container detection, loopback rewriting |
| `infra/tomlcfg.py` | one TOML overlay loader, one unknown-key policy |
| `api/__init__.py` | the typed operation surface: one entry point per operation, called by both surfaces |
| `api/lifecycle/claim.py`, `wait.py`, `ready.py`, `heartbeat.py`, `complete.py`, `merge.py`, `brief.py`, `reservations.py` | the work queue, one module per area (`api/lifecycle/` re-exports the public names): claim and worktree adoption, wait, next, heartbeat/release, complete, merge, brief, and the reservation queue they share |
| `api/knowledge/lessons.py`, `retrieval.py`, `pairs.py`, `research.py`, `bugs.py`, `bug_close.py`, `regression.py`, `sessions/`, `memory.py` | what the project remembers, one module per area (`api/knowledge/` re-exports the public names) |
| `api/reporting/overview.py`, `records/`, `health.py`, `views.py` | read-only questions, one module per area (`api/reporting/` re-exports the public names): status, show, doctor and recover, board and render |
| `services/leases/` | acquire/renew/release, crash scanning, salvage advice |
| `services/gates/defs.py`, `runner.py`, `testcmd.py`, `evidence.py`, `mutation.py`, `outcomes.py`, `reviewers.py` | gates, one module per area (`services/gates/` re-exports the public names): definitions, execution, the test-command advice, evidence fingerprints, mutation and regression-test verification, recorded outcomes, reviewer independence |
| `services/flow/` | open a request, `pr sync` (merged / changes requested / closed / approved), version plans and cuts ([R16](RESEARCH.md)) |
| `services/review/` | reviewer backends — any LLM, four wire formats |
| `services/sessions/` | prompt provenance, redaction, replay, bundles |
| `services/companions/` | detect and register the MCP servers that serve the gates |
| `services/importer/` | read an existing project's todo/lessons/ADR/research/journal/OptMem corpus and PROPOSE it as a queue; `verify_import` answers whether it is still true and whether anyone finished it |
| `services/help.py` | `ddflow help`: narrative from templates, capability inventory generated from the live tool table |
| `services/adopt/`, `cleanup/`, `prompts.py` | install, worktree classification, templates |
| `services/enforce/hooks.py`, `precommit.py`, `staged.py`, `leasecheck.py`, `views.py`, `driftchecks.py`, `trailers.py` | the commit hook and its commit-time gates (the `services/enforce/` package re-exports the public names) |
| `views/markdown/` | the generated views and the budgeted brief |
| `surfaces/cli.py` | argparse |
| `surfaces/mcp/` | MCP stdio server |
| `config/` | documented knobs, TOML + env, and the one family map |

The layer map above and this table are hand-maintained prose and are re-homed by ONE
consolidation pass after a split wave lands, not by each split lane (a lane re-homes only
its own module's code and its constants fragment —
[`docs/ddflow/decisions/split-convention.md`](ddflow/decisions/split-convention.md)). The
constants a module declares live one file per module under
`docs/ddflow/constants-exemptions.d/<dotted.module>.toml`, never in a shared register.

**File size (r-small-files).** A tracked `.py` file, source or test, over
`[quality].max_file_bytes` (default 30000 bytes) is split into a package whose `__init__`
keeps the old import path, so a lease covers a small file and a small-context model can read
it. `tests/test_file_size_ratchet.py` fails a new oversized file and an exempt file that grew;
the exemptions are the shrink-only baseline `tests/guard_baselines/file_size_baseline.txt`
(`path | bytes | reason`, one per line; a split deletes its own line). `ddflow doctor` lists
the files over the limit. The per-area `MAX_*_LINES` caps in the layout tests are line caps
with their own reasons and stay.

**Dependencies.** Three runtime dependencies: **Jinja2** (the prompt and
export templates), **tomlkit** (config write-back that keeps comments and layout) and
**PyYAML** (skills only: SKILL.md front matter, sync sidecars; imported lazily inside the
functions that need it, D-unify-deps-r2),
declared in `pyproject.toml` and decided in `docs/ddflow/decisions/unify.md` (D-unify 1).
Everything else is an optional extra. Each is to be imported in exactly one adapter module
(`importlinter-extras-one-adapter` enforces it) with a standard-library fallback; two adapters
have landed and two extras are declared but not yet used. Where the extra is absent the fallback below runs and the
missing extra is reported (a `ddflow doctor` line); a gate or check that needs the extra and
cannot run is recorded `unavailable`, never passed:

| Extra | Library | The one adapter | Fallback |
|---|---|---|---|
| `ddflow[search]` | rapidfuzz | `core/fuzzy.py` | difflib |
| `ddflow[rag]` | model2vec (sqlite-vec is declared, not yet used) | `services/embed.py` | BM25 only |
| `ddflow[watch]` | watchfiles | not landed yet (declared in `pyproject.toml`) | polling |
| `ddflow[mcp-sdk]` | mcp | not landed yet (declared in `pyproject.toml`) | the stdlib stdio engine |

`services/prompts.py` still carries a standard-library fallback renderer so a stripped
deployment starts; it is a tested, loud degraded path, not a second implementation.

**`infra/proc.py` exists for one reason.** ddflow runs as an MCP server
over **stdio**: the JSON-RPC session is this process's stdin and stdout.
`subprocess.run(...)` with no explicit `stdin=` hands the child that same pipe, so a
child that reads stdin — an arbitrary shell command in a gate, a reviewer CLI, an `npx`
that wants to prompt — eats the protocol bytes or closes the descriptor. The server then
exits **zero**, with an empty stderr, and the client sees a closed stream with nothing to
explain it. All twelve call sites had this. `proc.run` defaults to `stdin=DEVNULL`, and a
ratchet fails the suite if any module reaches for the stdlib directly.

## Shared interfaces

D-unify replaced one-off implementations with one module per concern. Each row names the
module that owns the concern; a second implementation elsewhere is a bug, and a guard in
`tests/test_architecture_guards.py` (baselines under `tests/guard_baselines/`) or an
import-linter contract counts the stragglers and can only go down.

| Concern | The one module | What it gives |
|---|---|---|
| git | `infra/git.py` | every git call: timeouts, status and path parsing, `GitResult` |
| processes | `infra/proc.py` | `run`, `popen`, `capture` (timeout, optional input, a `Captured` result), `spawn_stdio` (a child whose pipes are spoken to, as a stdio probe does), `spawn_shell`, `kill_group`: stdin detached, process group killed |
| files | `infra/fsio.py` | `atomic_write`, `replace_text`, `file_lock`, `ensure_ignored_dir`, `repo_rel`, managed regions; `scratch_dir` and `temp_text` for temporary directories and files |
| TOML writes | `infra/tomlcfg.py` | `upsert`, `remove`, `move_keys` (tomlkit), the overlay readers; `services/configwrite/` validates then writes `config.toml` |
| time | `core/clock.py` | the one timestamp parser and writer, durations, ages |
| graphs | `core/graph.py` | closure, cycles, topological order, longest chains, transitive reduction |
| globs | `core/globs.py` | one glob semantics (`match`, `inside`, `overlap`); `core/globspec.py` reads a list |
| redaction | `core/redact/` | one Redactor with named profiles, used by the log, views, exports and bug reports |
| definition records | `core/defs.py`, `core/records/` | the managed-definition record every kind shares; the fold's record dataclasses |
| event evolution | `core/upcasters.py` | per-kind payload versions and the upcasters that read old events |
| overlay loader | `services/overlay.py` | `OverlayLoader`: config path, then `.ddflow/<dir>/`, then shipped; eject, drift, validate |
| machine-local state | `infra/localstore.py`, `services/slots.py`, `services/changes.py` | `LocalStore` (read, write, lock, trim `.ddflow/local`; the release check and the self-upgrade state use it, while the ticks, waits, quota, upgrade-notice and flake stores keep their own flat files), counting-semaphore `Slots`, content-based `ChangeDetector` |
| command registry | `surfaces/registry/`, `surfaces/declared/` | `Command` and `Param`: one declaration generates the argparse parser, the MCP tool, its schema and the parity exemptions |
| CLI executor | `surfaces/cliexec.py`, `registry.CliPolicy` | a declared command with `call` and `render` runs with no `cmd_*` function: `--json` prints the MCP tool's body, a refusal has the tool's lead, the human reads `render`; a `CliPolicy` states what prints differently (the identity as typed, stderr notes, which exits show a result) |
| record surface | `api/records/`, `surfaces/records.py` | `RecordKind`: the seven verbs (list, show, add, edit, remove, search, revise) on the CLI and MCP |
| MCP protocol | `surfaces/mcp_protocol.py` | which protocol revisions are served and how a reply is shaped for each |
| search | `services/searchcore/`, `services/search.py` | `SearchSource` registry, rankers (`core/rank.py`), bounded regex check; `ddflow search --source` |
| context pack | `services/contextpack.py`, `services/embed.py` | ranked candidates cut to one budget, cited and fenced as data; the one `Embedder` |
| approval | `services/approval.py` | approve-by-digest: `grant`, `check`, `use` |
| command running | `services/cmdrunner.py` | `CommandRunner`: every operator-configured command, with timeouts and an `unavailable` outcome |
| guidance | `services/guidance/` | one engine for rules and decisions: scope, resolve, inject, checks, waivers, review |
| kind pipeline | `config_sections/_kinds.py`, `services/gates/kinds.py` | item kind to gate pipeline, `gate_applies` (`applies_when`, and `needs_branch`: a phase has no branch, so its merge gate reads not applicable), evidence rules |
| item creation | `services/items.py` | `add_task`: the one way a task is created |
| identity | `services/identity.py`, `core/agentname.py` | who is calling, and what an agent name may contain |
| host | `infra/hostinfo.py`, `infra/signals.py` | this machine's names; load, memory and disk signals |
| tree lifecycle | `infra/worktree/`, `services/cleanup/`, `services/tree_owner.py` | create, merge and remove worktrees; classify them; whose tree a command stands in |
| cadence and triggers | `services/ticks.py`, `services/cadence.py`, `services/triggers.py`, `services/schedule.py` | opportunistic periodic work, count-based due passes, event triggers, scheduled definitions |
| digest | `core/digest.py` | the one hashing and content-digest module |
| text | `core/slug.py`, `core/textcut.py`, `core/budget.py` | slugs and safe names, the one clipper, the token and character budget |
| config knobs | `config_sections/_docs.py` | `knob()` and `declare()`: a knob is declared once, on its field |
| compatibility | `services/upgrade_plan.py`, `services/migrations/`, `services/repairs/` | `ddflow upgrade --plan`, versioned migrations and data repairs |
| upgrade chain | `services/upgrade_manifest.py`, `services/upgrade_apply/`, `services/backups.py`, `services/upgrade_status.py` | the shipped `templates/upgrade/changes.toml` manifest, `--apply` with a backup first, local backups and snapshots, `--status`/`--history`/`--resume` |
| upgrade at run time | `services/upgrade_start.py`, `services/upgrade_notice.py`, `services/upgrade_check.py`, `services/selfupgrade.py`, `services/upgrade_dryrun/`, `infra/release_index.py`, `services/install_info.py` | the proposal at server start, the one-line notice, the cached release check (the one HTTP GET, in `infra/release_index.py`), `--self` by install method, the rehearsal on a throwaway clone |
| harness registry | `services/harnessreg.py`, `ddflow/harnesses/*.toml` | one strict TOML descriptor per coding agent (MCP file shape, rules surface, slash commands, hook style); absent, `none = true` and a value are three different facts |
| hook core | `services/hookio.py`, `surfaces/declared/hooks.py` | `NORMALIZERS` and `EMITTERS`: the agent's hook payload to one `HookPayload` and the reply back in its dialect; the handler per event is in `api/setup/` |
| harness identity | `infra/harness_identity.py` | the identity declared on an MCP connection, recorded against the harness process so its shell commands share it |
| flake log | `services/flakes.py` | failing test ids and tails from a runner's output, and `.ddflow/local/flakes.jsonl` (a test that failed and then passed on the same tree) |
| id column | `surfaces/render.id_cell` | an id padded to a column and never cut (a shortened id is one `show` rejects) |

### Where the remaining lines are

Measured at the end of the cleanup (newline count of every `.py` file, `ddflow/` 105,182
lines in 386 modules, `tests/` 123,571 in 582): `services/` 48,021, `api/` 18,409,
`surfaces/` 15,798, `core/` 10,479, `infra/` 7,481, `config_sections/` 2,547, `views/
1,456, `config.py` 966, `__init__.py` and `__main__.py` 25. The cleanup slices changed `ddflow/` by -186 lines and `tests/` by
+3,630 (the pins they added outweigh the helpers they removed), so the interfaces above
removed duplicated *patterns* (the guard baselines fell: deferred imports 534 -> 37,
subprocess calls 13 -> 1, `write_text` 10 -> 0, tempfile 6 -> 0, complexity D-or-worse
100 -> 58) far more than they removed *lines*. The lines are features, not duplication:
ddflow grew from 73,400 lines at the start of D-unify because upgrade, scheduling,
adaptive flow, harness adapters, id schemes, exports and reporting landed beside it.

## Adding a feature as data

Each of these is a declaration; none needs a new branch in a surface, the fold or a
renderer. The guards fail the suite if a change reintroduces the pattern by hand.

- **A command.** Add a `Command(path=..., summary=..., tool=..., params=..., call=..., render=...)`
  to the group's module under `surfaces/declared/` (`GROUPS` gives its help line). The CLI
  parser, the MCP tool with its schema, and the CLI function (`surfaces/cliexec.py`, from
  `call` and `render`) are generated; a command whose output cannot be one `render` of the
  tool's Outcome (stdin, streaming, an exit code that is not the Outcome's) keeps a `cmd_*`
  handler in `surfaces/commands/`; what a command deliberately does
  not do on the other surface is a field (`surfaces/exemptions.py`), not a test table.
  `python -m ddflow.surfaces.tool_table` rewrites the README tool table.
- **A record kind.** Declare a `RecordKind` with `declare(...)` in `api/records/` (name,
  `def_kind`, fields, columns, filters, verbs). The def kind is registered in
  `core/defs.py` (`DEF_KINDS`), which brings history, provenance, digest, replay and the
  add-time duplicate check. `surfaces/records.py` generates the CLI verbs and MCP tool.
- **A knob.** Add a field with `knob(default, doc=..., choices=..., strictest=...)` inside a
  `@declare("<section>")` dataclass in `config_sections/`. The doc, enum check, strictest
  fallback and `config --explain` row follow; a ratchet fails a knob declared twice.
- **An asset** (a prompt, export template, doctype, schedule). Put the file under
  `ddflow/templates/` and load it through an `OverlayLoader` (`services/overlay.py`) so a
  project can override, eject and validate it; do not add a loader of your own.
- **A tick.** `ticks.register(Tick(name, every_s=..., budget_s=..., target="pkg.mod:fn"))`
  in `services/ticks.py`. It runs from `api._base._load` when due, is budgeted and cut,
  and never raises into the command.
- **A trigger.** Write `.ddflow/triggers/<id>.toml` (event, key, window, debounce,
  cooldown, action); `services/triggers.py` validates and evaluates it and files the queue
  item from its job's template. Count-based due passes belong in `services/cadence.py`.
- **A search source.** `searchcore.register(FuncSource(name, kinds, fn))` returning `Hit`
  rows, as `services/search.py` does for the log, rules, skills, agents, jobs and schedules.
  `ddflow search --source` and the context pack pick it up.
- **A harness.** Add `ddflow/harnesses/<id>.toml` (the file name is the id). The loader in
  `services/harnessreg.py` rejects an unknown key, a wrong type or a duplicate rank, and a
  command-hook style names a normalizer and an emitter that must exist in
  `services/hookio.py`; `adopt`'s MCP, rules and command tables are views over it.
- **A pipeline.** Register an item kind in `config_sections/_kinds.py` (`KindSpec`), or
  set `[gates].kind_pipelines.<kind>` in config; `services/gates/kinds.py` resolves the
  gates, and `[gate.<id>] applies_when` narrows them by the files the item declares.

## What is deliberately absent

- **No daemon.** Every command is a short-lived process. A daemon would be a second
  thing to crash, and its state would be the very thing the log already is.
- **No required embeddings.** BM25 ranked correctly on every probe query including a
  synonym-only one ([R4](RESEARCH.md)). Local embeddings are the optional `ddflow[rag]`
  extra, never downloaded at runtime, with BM25 as the fallback.
- **No MCP SDK in core.** The stdio transport is stdlib JSON-RPC (`surfaces/mcp_protocol.py`).
  The official SDK is declared as the optional `ddflow[mcp-sdk]` extra for a future network
  transport; no module imports it yet.
- **No incremental projector.** An incremental updater is a second implementation of
  `fold` that can disagree with it, and a cache that silently disagrees with its source
  is worse than no cache. `rebuild` drops and re-derives; at 407k events/s it can afford to.
- **No third hierarchy level.** Phase → task, plus dependencies that may cross phases.
  Anything deeper is representable by a cross-phase dependency and costs more in
  bookkeeping than it buys.
