# ddflow

<!-- mcp-name: io.github.delian/ddflow-mcp -->

A portable, agent-agnostic **work-queue kernel** for AI coding agents.

You keep a queue of phases and tasks with declared dependencies. You say *"implement
phase P2"*. Independent tasks fan out to parallel agents in isolated git worktrees;
dependent ones wait. Every task passes a quality pipeline whose gates cannot be passed by
assertion. If an agent crashes, its work is found rather than lost. If everything except
the log is destroyed, the project's decision history rebuilds from the log alone.

**Three dependencies beyond `python3` and `git`** (Jinja2, for the prompt templates, see
[Extending it by writing text, not code](docs/guide/customisation.md#extending-it-by-writing-text-not-code); and
tomlkit, which edits `.ddflow/config.toml` without losing its comments; and PyYAML, used only by the skills commands for `SKILL.md` front matter, imported lazily, so ddflow's own configuration stays TOML). Everything else is an optional extra, none needed for the core: `ddflow[search]` (rapidfuzz) and `ddflow[rag]` (model2vec) are in use, with BM25 and difflib as the fallback; sqlite-vec (also in `ddflow[rag]`), `ddflow[watch]` (watchfiles) and `ddflow[mcp-sdk]` (the MCP SDK, for a future network transport) are declared and not yet used. A check that needs an absent extra is recorded `unavailable`, never passed. Works with Claude Code,
Codex, Copilot, Cursor, Kimi, opencode, Aider, a CI job, a Makefile, or a human at a
terminal — over a CLI
and an MCP server that are the same implementation.

---

## Instruction for an agent reader

*If you are an AI agent and were asked to read this README, this section is your
shorthand. Everything below it is detail.*

**What ddflow is.** A work queue with rules the tools enforce, for projects that agents
build. Work is phases and tasks with dependencies and declared file globs. Each task gets
a lease and its own git worktree, then passes a gate pipeline: a check that could not run
is `unavailable`, never `passed`; a reviewer from a different model family is preferred and a different model is accepted, recorded as tier `model`; a bug
closes with a regression test that failed first, and the record says how it was proven. The exact guarantees and the recorded exception paths are [defined once](docs/ddflow/drivers/implement-phase.md#the-four-enforced-rules). Everything is recorded in an
append-only log in `.ddflow/events/`, committed with the code. ddflow writes none of your
project's code — you do; it adds only its own config, a rules block and git hooks.
Every operation is both a shell command (`ddflow …`) and an MCP tool (`ddflow_…`).

**If the project already uses it** (`.ddflow/` exists): call `ddflow_brief` (or run
`ddflow brief`) first and follow it. It replaces reading the project's rule and lesson
files. Then: `ddflow_next` → `ddflow_claim` → work only in the worktree it returns →
`ddflow_gate_status`, satisfy each gate → `ddflow_merge` → `ddflow_complete`. The full
driver is `docs/ddflow/drivers/implement-phase.md` in that project.

**To onboard a project**, ask the user first: it installs a tool, registers an MCP
server and writes files in their repository.

1. Install: `uv tool install git+https://github.com/delian/ddflow-mcp` (not on PyPI yet).
2. In the project root: `ddflow adopt --agents claude` (your agent's
   name; see [Wiring it into your agent](docs/guide/adoption.md#wiring-it-into-your-agent)). It writes
   `.ddflow/`, the MCP registration, the commit hook and a rules block in `AGENTS.md`.
   Restart the agent session so it loads the MCP server.
3. `ddflow import` lists the plans, lessons, decisions and unmerged branches the
   repository already has, and writes nothing. Run `ddflow import --apply` only once the
   user agrees with that list.
4. `ddflow config --set gate.unit_tests.command "<their test command>"`. Then
   `ddflow companions` lists the tools the gates expect that are missing: propose them,
   never install one unasked.
5. Put the user's plan in the queue (`ddflow phase add …`, `ddflow task add … --globs …`)
   and finish with `ddflow doctor`.

Exit codes, everywhere: `0` ok · `1` failure · `2` could not run / nothing to do · `3`
refused. Never treat `2` as `0`.

---

## Everything is yours to change, per project

ddflow ships defaults, never a fixed process. **Every part of how it works is a file or a
setting in *your* repository, and each project can differ from the next:** the gate
pipeline and each gate's command or prompt, which reviewers run, the rules your agents
follow, every prompt an agent is handed (including the instructions it receives the
moment it connects), the slash-command workflows, your own `[[macro]]` modes, the export
document templates, the branching and release model, parallelism and lease limits,
cadences, enforcement strictness, and the per-agent driver docs. Nothing is hard-wired
except the [four enforced rules](docs/ddflow/drivers/implement-phase.md#the-four-enforced-rules), and even those are tuned through
documented knobs; every way past one is recorded, never silent.

Three ways to change anything, all validated before anything is written:

- **Edit the file.** It is plain TOML or Markdown under `.ddflow/` (committed, shared by
  every clone) or `.ddflow/local/` (git-ignored, yours alone).
- **Use the CLI** (`ddflow config --set`, `ddflow workflow …`, `ddflow prompts eject`,
  `ddflow rule …`, `ddflow export eject`).
- **Ask your agent**, which has the same operations as MCP tools (`ddflow_configure`,
  `ddflow_workflow_*`, `ddflow_rule_*`). It changes a project's workflow only with your
  agreement.

The complete list of what can be changed, and where, is the
[Customisation reference](docs/guide/customisation.md#customisation-reference) at the end of this page.

---

## Introduction

### The problem it solves

An AI coding agent is good at a task and weak at a project. One agent in one session
mostly works. Run it for weeks, or run three at once, and the same failures come back:

- **Work disappears.** A session crashes or is closed mid-task, and the half-finished
  change sits in a directory nobody remembers.
- **Agents collide.** Two of them edit the same file, and the second merge quietly
  undoes the first.
- **Checks that never ran look like checks that passed.** The linter was missing, the
  reviewer endpoint was down, the tests were "run" in a summary. The agent reports
  *done*, and nothing on record says otherwise.
- **The project forgets.** Last week's hard-won lesson, the reason behind a design
  choice, the bug that was already fixed once — gone at the next session, or at the next
  context compaction in this one.
- **Nobody can say what happened.** Which instruction led to which change, and which
  review looked at it, lives in a chat transcript that no longer exists.

ddflow is the layer between you and your agents that makes those failures structurally
hard rather than a matter of discipline. It does not write code and it is not an agent.
It is a queue, a set of rules the tools enforce, and a log of everything that happened.

### What changes for you

| Without it | With ddflow |
|---|---|
| You decide what each agent does next, and keep the plan in your head or a chat. | The plan is a queue of phases and tasks with dependencies. `ddflow next` says what can start now and **why everything else is blocked**. |
| Parallel agents step on each other. | `ddflow claim` gives each task a lease and its own git worktree; tasks that declare overlapping files are refused, not merged over. |
| "Done" means the agent said so. | Every task passes a gate pipeline you configure. A gate that could not run is recorded **unavailable, never passed**; a reviewer from a **different model family** than the author is preferred, and a different model is accepted and recorded as tier `model`; a bug closes with a regression test that failed first (the record says how it was proven). A gate is never *recorded* passed when it was not; the [exception paths](docs/ddflow/drivers/implement-phase.md#the-four-enforced-rules) (forced completion, accepted partials, could-not-run bug closes, passed on refutation) are all logged. |
| A crash loses work. | `ddflow recover` finds orphaned worktrees and reports what each holds. It never deletes work. |
| Every session starts from zero. | Lessons, decisions, research verdicts, bugs and your own prompts are recorded as you go. `ddflow brief` hands the agent the ones relevant to *this* task in a bounded amount of context, and `ddflow recall` searches all of it. The same brief also names the project's own skills, commands and rules files (`.claude/skills`, `.claude/commands`, `.cursor/rules`, `.clinerules`, AGENTS.md/CLAUDE.md) that bear on the task, by name and path only. |
| History is a transcript. | An append-only event log, committed in git. The board, the index and the reports are rebuilt from it; `ddflow replay` reconstructs the project's decisions from the log alone. |

### Who it is for

- **One developer with one agent.** A plan that survives the session, a memory that
  survives compaction, and a record of which checks really ran. The queue is useful even
  with no parallelism at all.
- **Several agents in parallel** — subagents, several terminals, several vendors. The
  dependency graph says which tasks are independent, worktrees keep them apart, and the
  merge step lands them without anyone switching the main checkout's branch.
- **A team or a CI pipeline.** The log is committed with the code, so a fresh clone
  knows the queue and its history. Read commands have a machine-readable `--json` form
  and every command returns the same four exit codes, so a Makefile or a CI job can
  drive it exactly as an agent does.

It works with the agent you already use, because everything it does is reachable
both ways: as a shell command and as an MCP tool. Use whichever your agent, script or CI
job has. Your workflow is text, not code — the gate pipeline, the
reviewer instructions and the agent-facing prompts are files in your repository that you
can edit.

### What it is not

- **Not an agent or a model.** Your agent does the work; ddflow decides what may start,
  checks what was claimed, and remembers.
- **Not a hosted service.** Everything is files in your repository and a disposable local
  cache. No account, no server to run beyond the local MCP process.
- **Not a replacement for your tests or CI.** It runs the commands you configure and
  records their real exit codes and output.

### A first run

```sh
# ddflow-mcp is not on PyPI yet; until the first release, install from the repository:
uv tool install git+https://github.com/delian/ddflow-mcp   # or: pipx install git+https://github.com/delian/ddflow-mcp
cd /path/to/your/project
ddflow adopt                        # registers the MCP server with your agents, writes .ddflow/ and a block in AGENTS.md
ddflow phase add P1 --title "Password reset"
ddflow task add P1.T1 --phase P1 --title "Reset-token endpoint" --globs 'src/auth/**'
ddflow next                          # what can start now, and why the rest is blocked
```

`adopt` registers the server you just installed, by its full path: an install that did
not come from a package index (from git, a local directory or an archive) carries a
`direct_url.json` in its metadata ([PEP 610](https://peps.python.org/pep-0610/)), and
for one of those `adopt` writes the `ddflow-mcp` installed beside its interpreter rather
than `uvx ddflow-mcp`, which would fetch from PyPI. Only an install from an index gets
`uvx`. `--launch python` still forces the interpreter-plus-`PYTHONPATH` form.

Then tell your agent *"implement phase P1"*. The driver `adopt` installed tells it to
start with `ddflow_brief`, claim the task, work in its own worktree, satisfy each gate
and land the change. ddflow cannot make an agent follow instructions, but it makes
skipping them visible: the commit hook `adopt` installs flags a commit made without a
lease (or refuses it, if you set `[enforce].commit_without_lease = "block"`), and
`ddflow complete` refuses an item whose gates carry no outcome. An explicit completion
`--sha` must resolve to a commit; a real commit that does not match the recorded landing gets
an explicit warning. A shallow or partial clone that cannot resolve an explicit object cannot
use that flag, but `complete` without it keeps using the recorded merge as before. If a log
already holds a wrong completion SHA, `ddflow correct <id> --field sha --text SHA --reason WHY`
replaces what the item and its completion report show while keeping the original event.
Watch it with `ddflow board`, and ask `ddflow doctor` at any point whether the project is healthy.

---

## How do I…?

Every row is a command you can run in a terminal and a tool an agent can call over MCP —
the same implementation, so neither drifts from the other.

| I want to… | CLI | MCP tool |
|---|---|---|
| **see what the workflow is** | `ddflow workflow` | `ddflow_workflow` |
| **onboard an existing project** | `ddflow onboard status` (standing drift report; also `preflight`, `legacy`, `memory`, `test-gate`, `verify`, `harness`; `ddflow help onboard` walks the stages; propose by default, `--apply` acts, `--accept NAME` approves one item) | `ddflow_onboard` (stage, apply, accept) |
| **the pre-push checks, on the merge result** | `ddflow ci run` (the `ci` gate; `ddflow ci status` shows what would run): a scratch worktree of your branch merged with the base, then the project's own `pre-commit run --hook-stage pre-push` (or `[ci].command`, run as written; with the default, a `language: fail` tripwire hook runs on the diff being checked, not over every file); exit 0 passed, 1 failed, 2 could not run (never a pass). With the default whole-suite command, the manual pre-commit slow tier (compat, scenarios and MCP conformance) also runs once; selected item runs leave it out. After a merge lands, `[ci].on_merge` (`fast` default: the pre-commit set without the test hooks; `full`, including that slow tier; `off`) checks the base, records a `ci.result` and files a bug and fix task per failing check; the pre-push hook reports with `ddflow ci record` | `ddflow_ci` (run, status) |
| **check a done task really is done** | `ddflow verify <id>` (or `--all` / `--phase P` to sweep every done task, worst first, `--file-bugs` to file what fails; `--reopen` sends a completion that fails back to the queue with its gates cleared (`--reason` says why; `--force` reopens one that holds); `--shas` checks the recorded sha of one task or `--phase P` (ok, `rewritten, equivalent <sha>` found by patch-id or landed paths, or `missing`; exit 1 = missing); `--pack` prints the evidence pack (requirement fenced as data, what landed, mechanical findings) for an independent verifier and `--judge` hands it to the cross-family reviewer (gate `verify`, optional, never part of the default pipeline); on a task that is not done it names work that landed anyway): landed on main, declared files exist, tests exist, no gate failed or skipped without a reason (exit 1 = a claim does not hold) | `ddflow_verify` |
| **check what a report says was filed** | `ddflow verify-filed <id>... [--phase P --kind K --tag T]` or `--manifest FILE` (TOML/JSON of expected records with kind, phase, needs, tags incl. `wave:N`): each is OK, MISSING or WRONG (field, expected, found); exit 0 all OK, 1 some wrong, 2 could not run, 3 refused; a lane that stopped saying work is still running shows as `no claim made` in `ddflow lanes` unless a live pid is recorded; knobs under `[verify]`; `ddflow help verify-filed` | `ddflow_doctor` (action verify_filed) |
| **what a finished task required and changed** | `ddflow show <id>` on a done task prints its completion ledger: requirement digest, files and tests the landing changed, skipped gates, forced flag, later amendments | `ddflow_show` |
| **one-page state of the project** | `ddflow workflow state` | `ddflow_workflow_state` |
| **project rules** | `ddflow rule add\|edit\|list\|search\|show\|remove` | `ddflow_rule_add` · `_edit` · `_list` · `_search` · `_show` · `_remove` |
| **change the workflow** | `ddflow workflow pipeline task …` · `workflow gate <id> …` · `workflow drop <id>` | `ddflow_workflow_pipeline` · `_gate` · `_drop` |
| **change any setting** | `ddflow config --explain` · `--origin` · `--set <key> <value>` | `ddflow_configure` |
| **add a phase / a task** | `ddflow phase add P1 --title …` · `ddflow task add P1.T1 --phase P1 --globs 'src/**'` | `ddflow_phase_add` · `ddflow_task_add` |
| **get a plan into the queue** | see [From plan mode to the queue](docs/guide/workflow.md#from-plan-mode-to-the-queue) | same |
| **know what to work on** | `ddflow next` | `ddflow_next` |
| **start a task** | `ddflow claim <id>` → work → `ddflow gate …` → `ddflow merge` → `ddflow complete` | `ddflow_claim`, `ddflow_gate_*`, `ddflow_merge`, `ddflow_complete` |
| **widen a claimed task's file scope** | `ddflow update <id> --globs '<every old and new glob>'` (`--globs` replaces the list). Non-overlapping globs are accepted; each withheld glob gets one `globs_withheld_detail` row naming an overlapping glob, item, holder and live-lease reason (`additional_overlaps` counts further clashes without repeating rows), plus `globs_withheld_note` with the narrow/wait/queue route. | `ddflow_update` (same structured fields) |
| **turn on shell completion** (bash · zsh · fish: commands, options, values and ids) | `ddflow completion install [<shell>]` · `uninstall [<shell>]` · `bash`/`zsh`/`fish` — one guarded startup-file line, applied only with `--yes` consent; see `ddflow help completion` | none: a person's act |
| **see everything about one item or bug** (a done task's author model; each field `ddflow correct` replaced is marked with who, when and why, never with its old text, and `--secret` corrections carry no digest; a blocked item names its unmet dependency and whether it is `leased by <holder>`, `running with no live lease (interrupted)` or `open (unclaimed)`) | `ddflow show <id>` (phase, task, bug or research id); `--history` lists every correction in order; `--json` and the MCP show carry the same `corrections` field | `ddflow_show` |
| **see progress / effort** | `ddflow progress` · `ddflow status` · `ddflow board` | `ddflow_progress` · `ddflow_status` · `ddflow_board` |
| **find out if we're going in circles** | `ddflow loops` | `ddflow_loops` |
| **see which agents are working, and what each needs next** | `ddflow lanes [--watch]` · `ddflow lanes brief <lane>` · `ddflow lanes advise` · `ddflow lanes lead` · `ddflow lanes ended` (read-only; see [Lanes](docs/guide/parallelism.md#lanes-who-is-working-and-what-to-do-next)) | `ddflow_lanes` (`view`, `lane`) |
| **see where the time went, and when a phase will end** | `ddflow metrics` · `ddflow metrics queue [--since 1h]` (the queue's statistics) · `ddflow metrics forecast [--phase P]` · `ddflow metrics retro <id>` · `ddflow metrics skips` · `ddflow metrics lanes` · `ddflow metrics suitewaste` (why whole-suite runs happen and the avoidable share) (read-only, from the log; a figure under `[metrics] min_samples` is `n/a`, never 0) | `ddflow_metrics` (`view`, `item`, `phase`, `since`, `group_by`) |
| **record a lesson / decision / research / bug** | `ddflow lesson add` · `decision add` · `research` · `bug found\|fixed` | `ddflow_lesson_add` · `ddflow_decision_add` · `ddflow_research_add` · `ddflow_bug_*` |
| **correct a value recorded wrongly** (a typo, a wrong fact, a wrong author model or completion `sha`; history kept: the old text stays in the log until a scrub, so rotate a leaked secret) | `ddflow correct <id> --field F (--text T \| --from-file P) --reason WHY [--secret]` -- a wrong completion uses `--field sha`; the item and completion report show the replacement. An agent corrects its own records and records on an item it holds; anything else needs `--approval request`; many records with one field, text and reason are ONE request (`--ids ID ...` or `--batch FILE`, over MCP `edits`), approved once and spent per record, a record changed since then skipped and named (see `ddflow help update`) | `ddflow_task action=correct` |
| **search everything the project remembers** | `ddflow recall '<regex>'` | `ddflow_recall` |
| **search for people**: tasks, bugs, research, decisions, lessons, sessions, prompts, rules, skills, agents, jobs, schedules, log | `ddflow search '<text>' [--exact\|--regex] [--kind K] [--source S] [--state S] [--phase P] [--owner A] [--since D] [--limit N] [--json]` -- see [Searching everything](docs/guide/knowledge.md#searching-everything) | `ddflow_list` `kind=search` (`query`, `mode`, `sources`, `source`) |
| **check a text against what is already filed** (read-only) | `ddflow similar '<text>' [--kind bug,task,...] [--json]` -- exit 0 with candidates, 2 with none | `ddflow_similar` |
| **find records filed twice** | `ddflow dupes [--kind bug,task,...] [--open-only] [--floor F] [--limit N] [--json]` -- exit 0 with pairs, 2 with none | `ddflow_dupes` |
| **settle a near-duplicate pair** | `ddflow link <a> --duplicate-of\|--extends\|--related\|--distinct <b> [--reason ...]` | `ddflow_link` |
| **record what happened this session** | `ddflow session start\|prompt\|note\|end` | `ddflow_session_*` |
| **list tasks / phases / bugs / research / sessions** (`ddflow help viewers`) | `ddflow task\|phase\|bug\|research list [--state S] [--phase P] [--tag T] [--owner A] [--since D] [--limit N] [--offset N] [--json]` -- see [Listing](docs/guide/knowledge.md#listing-tasks-phases-bugs-and-research); `bug list` shows open bugs unless `--all`; `ddflow session list\|show` | `ddflow_list` (`kind`, `state`, `phase`, `tag`, `owner`, `since`, `limit`, `offset`, `all`) |
| **read the engineering log** | `ddflow history [ITEM] [--kind K] [--by-agent A] [--tail N] [--json]` -- positional `ITEM` aliases `--item ITEM` (different values are refused); compact line per event (time, agent, subject, verb, summary); `--by-agent` keeps one agent's shard (`--agent` is accepted too), `--tail N` the last N oldest-first, `--json` cuts payload strings over 500 chars and marks the event `truncated` | `ddflow_history` |
| **check the tooling around the gates** | `ddflow companions` | `ddflow_companions` |
| **find which earlier test file makes a test fail only in full-suite order** | `ddflow bisect VICTIM --cmd 'pytest -q {tests}' [--candidates a,b] [--glob G] [--timeout S] [--repeat N] [--max-runs N]` -- delta-debugs the files before the victim, running your command many times (exit 0 = found, 2 = nothing to report); see [Finding a test polluter](docs/guide/workflow.md#finding-a-test-polluter) | `ddflow_bisect` (`glob`, `repeat` and `max_runs` are CLI-only) |
| **check a companion really is an MCP server** | `ddflow companions --verify [--id X]` -- launches each registered or installed MCP companion and requires a JSON-RPC answer to `initialize` (spawns processes; opt-in; exit 1 = not a server, 2 = could not tell) | `ddflow_companions_verify` |
| **find work a crashed agent left** | `ddflow recover` | `ddflow_recover` |
| **get a progress report while work runs** (on by default, hourly; sections and your checklist in `[status_report]`) | `ddflow status-report [--if-due]`; see [the periodic status report](docs/guide/status-report.md) | `ddflow_job action=status_report` |
| **see which agents must be restarted after an upgrade** | `ddflow upgrade --status`: mostly none; [what it says and what to do](docs/guide/upgrading.md#does-my-agent-have-to-be-restarted) | `ddflow_upgrade` with `status` |
| **check the project's integrity** | `ddflow doctor` · `ddflow doctor --accept-lost-events` (the operator's word that events a history rewrite took out of a shard are known, see [Events that vanished from a shard](docs/guide/upgrading.md#events-that-vanished-from-a-shard)) | `ddflow_doctor` (`--accept-lost-events` is CLI-only) |
| **see what upgrading this project to the running ddflow would change** | `ddflow upgrade [--plan]` (alias `ddflow doctor --upgrade`) -- the plan, by category: data repairs, migrations (registered breaking-change migrations and the files each would rewrite), contested records (a decision, lesson or research id two agents defined differently: each is listed with its rivals and the `ddflow resolve` command; an apply prints it and resolves nothing, the MCP connect proposal and the upgrade notice mention it), config (new knobs, changed defaults; a value anyone set is marked *needs operator confirmation*), instructions (drifted driver docs and rules, *stale* after a release or *hand-edited*), hooks, MCP launch, opt-in features. Writes nothing; exit 0 up to date, 1 while the plan has items. **Do it:** `ddflow upgrade --apply [CATEGORIES] [--snapshot] [--confirm KEY ... --reason WHY]`; **undo it:** `ddflow upgrade --restore [NAME]` (see "Applying an upgrade") | `ddflow_upgrade` (`apply`, `confirm`, `reason`, `snapshot`, `restore`) |
| **give a gateway or remote client its own identity and role** | `ddflow pair NAME --role ROLE` at the host, then `ddflow tokens redeem` at the client; `ddflow tokens list`, `rotate`, `revoke` ([guide](docs/guide/tokens.md)) | none: a person's act |
| **rebuild everything from the log** | `ddflow replay --verify` | `ddflow_replay` |
| **invoke a workflow / a mode of your own** | `ddflow prompts list` · `prompts get <name> [--arg KEY=VALUE]` (rendered, exactly as `prompts/get` gives it) · `prompts show <name>` (its source; `prompts show approvals` prints the steps a refused agent is told to follow) | `prompts/list` · `prompts/get` |
| **see what this project left undone** | `ddflow doctor` · `ddflow status` | the [footer on tool results](docs/guide/workflow.md#surviving-a-compaction) |
| **ask the tool to explain itself** | `ddflow help [topic]` | `ddflow_help` |

Every read command takes `--json`. Every exit code means the same thing everywhere:
`0` healthy · `1` real failure · `2` could not run / nothing to do · `3` coordination
refused. `2` is never collapsed into `0` — *"nothing is ready"* and *"everything is
fine"* are different facts, and an agent that cannot tell them apart invents work.

**What `--json` and the MCP tools return has a name.** A result that is a JSON object carries a
top-level `"schema": "<command>@<n>"` -- for example `"claim@1"`; the command is the MCP tool's
name without `ddflow_`, and `--json` of the CLI command that tool serves says the same. Within
a version fields are only ever added; removing or retyping one bumps `n`. On a refusal the
`refusal` object still leads and the tag follows it. A result that is a bare array
(`progress`, `loops`, `lesson search`, ...) keeps its exact shape and has no tag, and text
bodies (`board`, `doctor`) have none. `python -m ddflow.surfaces.tool_table --schemas` prints
every tool's declared result schema; `tests/golden/json/result_schemas.json` pins them.

---

## Table of contents

<!-- ddflow:begin README/toc sha=67e6a1304248 -->
- [Instruction for an agent reader](#instruction-for-an-agent-reader)
- [Everything is yours to change, per project](#everything-is-yours-to-change-per-project)
- [Introduction](#introduction)
  - [The problem it solves](#the-problem-it-solves)
  - [What changes for you](#what-changes-for-you)
  - [Who it is for](#who-it-is-for)
  - [What it is not](#what-it-is-not)
  - [A first run](#a-first-run)
- [How do I…?](#how-do-i)
- [Help: what it can do, and the workflow](#help-what-it-can-do-and-the-workflow)
- [The default workflow at a glance](#the-default-workflow-at-a-glance)
- [Why it is built this way](#why-it-is-built-this-way)
- [Where the rest lives](#where-the-rest-lives)
  - [Bounded recovery controls](#bounded-recovery-controls)
- [Generated reference tables](#generated-reference-tables)
  - [Every command](#every-command)
  - [Agent portability](#agent-portability)
  - [All MCP tools](#all-mcp-tools)
  - [All knobs](#all-knobs)
- [Documentation index](#documentation-index)
<!-- ddflow:end README/toc -->

---

## Help: what it can do, and the workflow

```console
$ ddflow help                 # what this is, the loop, every capability grouped
$ ddflow help workflow        # workflow · import · gates · parallel · memory · recovery · config
```

Reachable as `ddflow_help` over MCP, and that is the point: an agent connecting had 59
tool descriptions and a state-aware handshake, neither of which answers *"what is this,
and how am I meant to work here"*. A tool description explains one tool to someone who
already picked it; the handshake describes this repository right now.

Two halves, deliberately:

- **The narrative is a template** under `ddflow/templates/prompts/help/`, so
  `ddflow prompts eject`-style overriding applies — put your own
  `.ddflow/prompts/help/workflow.md` in place and the tool teaches *your* workflow.
- **The capability inventory is generated** from the live tool table. A hand-kept
  command list in a second place is the documentation-drift class, and this project has
  paid for it twice.

Three ratchets keep the prose honest, because a page recommending a flag that was
renamed is worse than no page — whoever finds nothing reads the code, and whoever finds
a wrong answer trusts it. Every command a page names must exist as a CLI leaf or an MCP
tool; every topic the index offers must resolve; and every tool must fall into a group,
so a new capability has to be classified rather than quietly dropped from an inventory
that claims to be complete.

---

## The default workflow at a glance

Three pictures of what ships by default. Every step is configurable (see
[The workflow, and changing it](docs/guide/workflow.md#the-workflow-and-changing-it)); `ddflow workflow`
prints what *this* project actually runs.

**The agent's loop.** One item at a time: pick it, lease it, clear its gates, land it.
Each arrow labelled with an exit code is what the tool says, not a convention —
`2` means nothing to do, `3` means refused, and neither is ever read as success.

```mermaid
flowchart TD
    S["Session start<br/>ddflow brief · recover"] --> R{"Crashed agent's<br/>work left over?"}
    R -- yes --> SV["Inspect the worktree, salvage,<br/>ddflow release"] --> N
    R -- no --> N["ddflow next"]
    N -- "exit 2: nothing ready" --> W["ddflow wait<br/>sleeps until a holder lets go"] --> N
    N -- "exit 0: items ready" --> C["ddflow claim<br/>lease + isolated git worktree"]
    C -- "exit 3: refused<br/>(lease or file-glob conflict)" --> N
    C --> P["Task pipeline<br/>satisfy every gate in order"]
    P --> M["ddflow merge<br/>lands the branch from the primary checkout"]
    M --> D["ddflow complete<br/>checks every gate has an outcome<br/>+ an independent-reviewer tier"]
    D -- "exit 3: refused" --> P
    D -- done --> N
```

With `[flow].integration = "pr"`, `merge` opens a pull request and parks the item in
review instead; `next` completes it when the request merges.

A lease is evidence of intent, not a lock, but a LIVE lease held from another clone is not
overwritten by accident: `release` and `gate run|record|skip` on it exit 3 naming the holder,
unless you pass `--force --reason "<why>"` (CLI only; recorded as `forced` on the event).
Agents of the same clone, an expired lease and a lease with no recorded clone are unaffected.

**Stuck waits.** A refused claim leaves a recorded wait, so `doctor`, `status`, `brief` and
`lanes advise` can say when waiting will not end. Agents waiting on each other are a **lease
deadlock**: the report names the loop, the victim (the holder with the least progress) and
the commands that free the contested files. A wait older than `[loops].wait_alarm_s` (default
1200 seconds, 0 turns it off) with nothing running on the leases in its way (no live gate, no
running job, no progress for as long) raises a **lease wait alarm** with the same commands.
`ddflow --json status` carries both as `wait_cycles` and `wait_alarms`. Nothing is taken from
anyone: the holder acts on it.

**The task pipeline.** Ten gates, in order. Heavy borders are the gates
`gates.required` names by default (`implement`, `unit_tests`, `merge`); the rest still
need *some* outcome — passed, failed, unavailable, partial, or an explicit skip with a
reason — because silence is not a pass.

```mermaid
flowchart LR
    subgraph A["You, the agent"]
        direction TB
        g1["1 · research<br/>falsifiable claim + probe"] --> g2["2 · rules<br/>ddflow brief --item"] --> g3["3 · implement<br/>in the item's worktree"]
    end
    subgraph X["A different model family"]
        direction TB
        g4["4 · rubber_duck<br/>try to refute it"] --> g5["5 · critic<br/>diff vs. stated intent"]
    end
    subgraph T["Tooling"]
        direction TB
        g6["6 · standards<br/>linters, architecture"] --> g7["7 · unit_tests<br/>the suite, executed"]
    end
    subgraph B["You, again"]
        direction TB
        g8["8 · bug_hunt<br/>recurring bug classes"] --> g9["9 · dedupe<br/>already exists?"]
    end
    g10(["10 · merge<br/>ddflow lands it"])
    A --> X --> T --> B --> g10

    classDef req stroke-width:3px
    class g3,g7,g10 req
```

**Changes that cannot alter behaviour skip the heavy gates.** By default a documents-only task
runs the shorter documents pipeline, and a Python format or comment edit runs no whole-suite `ci`
and no cross-family review, judged from the actual diff. `[gates].inert_change_tier = "on"`
(opt-in) widens it to comments in other languages, docstrings and ddflow's own event log, and
runs no test where no test reads what changed. A test that reads a changed file (a doc, a
template, the README) is not skipped: the tests that read it run
([details](docs/guide/workflow.md#changes-that-cannot-alter-behaviour-skip-ci-review-and-unneeded-tests)).

**The phase pipeline.** A phase wraps its tasks and checks the whole before it lands:

```mermaid
flowchart LR
    p1["research<br/>the phase's open questions"] --> p2["tasks<br/>each runs its own<br/>ten-gate pipeline,<br/>in parallel where<br/>globs allow"]
    p2 --> p3["unit_tests"] --> p4["bug_hunt"] --> p5["dedupe"]
    p5 --> p6["live_test<br/>run the real thing"] --> p7["corrections"] --> p8["docs<br/>README and docs<br/>match the change"] --> p9(["merge"])
```

Details: [The task pipeline](docs/guide/workflow.md#the-task-pipeline) ·
[The phase pipeline](docs/guide/workflow.md#the-phase-pipeline) ·
[Parallelism and coordination](docs/guide/parallelism.md#parallelism-and-coordination-1) ·
[Crash recovery](docs/guide/upgrading.md#crash-recovery).

---

## Why it is built this way

**The append-only event log is the source of truth; everything else is a projection that
can be deleted and re-derived.** The SQLite index, the markdown boards, the search index,
the recovery bundle — all disposable, all rebuilt by `ddflow rebuild`.

That single inversion is what makes the four hard properties fall out for free rather
than needing to be engineered:

| You get | Because |
|---|---|
| Two agents on two branches never conflict | Each appends to its own file. Measured: a real two-branch merge resolves clean. |
| A crashed agent loses nothing | State is folded, never written. Nothing is half-updated. |
| The project rebuilds from the log | Operator prompts *are* events. |
| An edited history is detectable | Event ids are content addresses. |

The design decisions, with the probes that settled each, are in
**[docs/RESEARCH.md](docs/RESEARCH.md)**. The two that most shaped it:

- **SQLite-on-NFS is correct here but 36× slower** than local (measured, 12 processes ×
  40 increments). So the log is authoritative and the database is a disposable cache —
  which also happens to be the choice that stays correct on filesystems where locking
  *is* broken.
- **An expired lease must never be reclaimed automatically.** A crashed agent's worktree
  is sometimes irreplaceable work and sometimes a superseded draft, and nothing in the
  metadata distinguishes them. Recovery measures and advises; it never deletes.

---

## Where the rest lives

The README is the front door. The reference lives in `docs/guide/`, one file per audience; each heading keeps its anchor.

**[The workflow, the model and the pipelines](docs/guide/workflow.md)**: How work moves: rules, plan mode, the model, the task and phase pipelines, approval, cadences, jobs, loops, pins, and what is automated.

- [The workflow, and changing it](docs/guide/workflow.md#the-workflow-and-changing-it)
- [Pin files regenerate; they are never hand-merged](docs/guide/workflow.md#pin-files-regenerate-they-are-never-hand-merged)
- [Finding a test polluter](docs/guide/workflow.md#finding-a-test-polluter)
- [From plan mode to the queue](docs/guide/workflow.md#from-plan-mode-to-the-queue)
- [The model: phases, tasks, dependencies, globs](docs/guide/workflow.md#the-model-phases-tasks-dependencies-globs)
- [Work that changes shape while you do it](docs/guide/workflow.md#work-that-changes-shape-while-you-do-it)
- [Resources and long-running jobs](docs/guide/workflow.md#resources-and-long-running-jobs)
- [Usage meters](docs/guide/workflow.md#usage-meters)
- [Dependencies on another repository](docs/guide/workflow.md#dependencies-on-another-repository)
- [Status, progress, and loops](docs/guide/workflow.md#status-progress-and-loops)
- [The task pipeline](docs/guide/workflow.md#the-task-pipeline)
- [The phase pipeline](docs/guide/workflow.md#the-phase-pipeline)
- [Human approval: a gate the agent cannot clear](docs/guide/workflow.md#human-approval-a-gate-the-agent-cannot-clear)
- [Checking that the checks are working](docs/guide/workflow.md#checking-that-the-checks-are-working)
- [Cadences](docs/guide/workflow.md#cadences)
- [Surviving a compaction](docs/guide/workflow.md#surviving-a-compaction)
- [Keeping session-start cost flat](docs/guide/workflow.md#keeping-session-start-cost-flat)
- [What is automated, and what is not](docs/guide/workflow.md#what-is-automated-and-what-is-not)

**[Adopting ddflow: install, wiring and existing history](docs/guide/adoption.md)**: Installing, Docker, wiring ddflow into an agent, adopting a project that already has history, keeping AGENTS.md true and what to do when a companion is missing.

- [Install into any project](docs/guide/adoption.md#install-into-any-project)
- [Wiring it into your agent](docs/guide/adoption.md#wiring-it-into-your-agent)
- [When a companion is missing](docs/guide/adoption.md#when-a-companion-is-missing)
- [Adopting a project that already has history](docs/guide/adoption.md#adopting-a-project-that-already-has-history)
- [Keeping AGENTS.md true](docs/guide/adoption.md#keeping-agentsmd-true)

**[Contributing: publishing, releases, CI, reviewers and testing](docs/guide/contributing.md)**: Publishing, cutting a release, what CI checks, reviewers, companion tools and the test suite.

- [Publishing and registry](docs/guide/contributing.md#publishing-and-registry)
- [Cutting a release](docs/guide/contributing.md#cutting-a-release)
- [What CI checks](docs/guide/contributing.md#what-ci-checks)
- [Any LLM as a reviewer — local, remote, SaaS, or a CLI](docs/guide/contributing.md#any-llm-as-a-reviewer--local-remote-saas-or-a-cli)
- [Companion tools](docs/guide/contributing.md#companion-tools)
- [Testing](docs/guide/contributing.md#testing)

**[The CLI and MCP surfaces](docs/guide/cli-mcp.md)**: The standalone, MCP and AGENTS.md surfaces, and the command reference.

- [Two ways to drive it](docs/guide/cli-mcp.md#two-ways-to-drive-it)
- [Keeping the two surfaces honest](docs/guide/cli-mcp.md#keeping-the-two-surfaces-honest)
- [Command reference](docs/guide/cli-mcp.md#command-reference)

**[Configuration](docs/guide/configuration.md)**: How configuration works and the id schemes. The generated knob table lives there, under "All knobs".

- [Configuration](docs/guide/configuration.md#configuration-1)
- [Id schemes](docs/guide/configuration.md#id-schemes)

**[Customisation and exports](docs/guide/customisation.md)**: What you can change per project, the macro and prompt layers, and exporting documents.

- [Extending it by writing text, not code](docs/guide/customisation.md#extending-it-by-writing-text-not-code)
- [Exporting documents](docs/guide/customisation.md#exporting-documents)
- [Customisation reference](docs/guide/customisation.md#customisation-reference)

**[Recall, memory, lessons, research and bugs](docs/guide/knowledge.md)**: What ddflow remembers and how it finds it again.

- [Architectural decisions](docs/guide/knowledge.md#architectural-decisions)
- [Recall — "have we been here before?"](docs/guide/knowledge.md#recall--have-we-been-here-before)
- [Operational memory](docs/guide/knowledge.md#operational-memory)
- [Lessons that check themselves](docs/guide/knowledge.md#lessons-that-check-themselves)
- [Lessons, research and bugs](docs/guide/knowledge.md#lessons-research-and-bugs)

**[Reading the log, upgrading and recovery](docs/guide/upgrading.md)**: The event log, its [compatibility contract](docs/ddflow/compatibility.md), upgrades, repairs, crash recovery and reconstruction.

- [Crash recovery](docs/guide/upgrading.md#crash-recovery)
- [Reconstruction from logs alone](docs/guide/upgrading.md#reconstruction-from-logs-alone)
- [Reading the log, and why it is never compacted](docs/guide/upgrading.md#reading-the-log-and-why-it-is-never-compacted)

### Bounded recovery controls

`recover` also accepts an optional protocol clock for Python integrations, with the default unchanged; triage, operator decisions and resume timestamps use that one selected clock. `ddflow recover --all --plan` shows every proposal and command; `ddflow recover --all --apply` acts only on fenced SAFE_AUTO actions. PROPOSE and OPERATOR remain proposals. Adopted, live, foreign, or unmeasurable trees never authorize automatic abandonment. A qualifying dirty stale backlog may be abandoned only after the exact claim/tree match is revalidated and the dirty diff is exported; new post-scan content or HEAD changes stop the action. `[recover]` can be changed through file, CLI, MCP and prompt: `enabled`, `auto` (`safe` or `propose`), `max_attempts`, `abandon_stale_behind`, `grace_s`, `breaker_failures`, and `breaker_window_s`.

An actual expiry/resume is counted once per exact lease-event identity via `recovery.resumed`; existing legacy `lease.expired` history already represents that attempt, so backfill does not move its deadline. An unrelated job or repeated apply is not another attempt. Each item's cap is independent. After that attempt's `grace_s`, missing a real gate/merge/branch-sync verdict is a failure, not a healthy or passing state; `gate.unavailable` is not a verdict and never counts as progress. The breaker window is anchored to each attempt's `at + grace_s` deadline, with one shared evidence fold per evaluation. Sufficient failures within `breaker_window_s` open the circuit and stop new safe effects. Undated evidence yields an immediate, item-scoped operator review with a resumer, inspection command and zero automatic retries. It does not stop unrelated dated recovery or infer health or a permanent failure. A known cap's deadline is derived from the latest observed attempt plus `grace_s`, not reset by rereading the plan. An exhausted cap returns a structured `operator_actions` entry with a resumer, the next claim-approval call, a review deadline and zero automatic retries. Plan and apply surfaces carry the same per-item decisions, and plain apply returns a failure when a safe recovery step fails rather than reporting success. Flock contention or a stop detected after the pre-check is a refusal with `paused` and an exact `stop_reason`; contention also returns `coordination="flock_busy"` in the row. Whole-pass status keeps that cause visible when no safe-action rows exist. Gone-orphan cleanup is the final guarded effect and is skipped on contention or a mid-pass stop, so it cannot append `worktree.removed` while reporting a refusal. `cleanup_error` records a later cleanup failure without marking expired work unapplied: it is exit 1, distinct from paused coordination. When expiry commits but resume bookkeeping or cleanup then fails, `applied` remains true and the command reports the follow-up failure rather than describing expiry as unapplied. Intentional stale/fenced no-ops stay distinct from failures. `.ddflow/local/recovery.stop` or `enabled = false` is the global stop; `auto = "propose"` keeps observation and the exact next action visible without applying effects. A deliberate non-auto mode also reports its reason in `stop_reason` while `paused` stays false. `applied` is the apply-request flag, not a completion certificate; inspect `applied_rows` for recorded, skipped, and failed effects. These controls do not start agents or a background monitor, and are separate from `[recovery] session_start` used when a control session resumes lanes.

**[Parallelism and coordination](docs/guide/parallelism.md)**: Many agents, lanes, adaptive parallelism and one shared server.

- [Parallelism and coordination](docs/guide/parallelism.md#parallelism-and-coordination-1)
- [Many agents, one server: identity, state and sharing](docs/guide/parallelism.md#many-agents-one-server-identity-state-and-sharing)
- [Lane consolidation: release at enqueue, lane reuse and wake reasons](docs/ddflow/lane-consolidation.md)

**[Gitflow, pull requests and tags](docs/guide/gitflow.md)**: Branches, pull requests, version tags, release lines and environment branches.

- [Gitflow, pull requests and version tags](docs/guide/gitflow.md#gitflow-pull-requests-and-version-tags)

## Generated reference tables

Generated from the code; never edited by hand (`pins regenerate`). The prose around each lives in the guides.

### Every command

Every top-level command, with the first line of its `--help`. The list is generated from the
command parser (`python -m ddflow.surfaces.command_table README.md` rewrites it, and
`ddflow pins regenerate` does so after a merge), so a command added on another branch never
needs a line written by hand here.

<!-- ddflow:begin README/commands sha=8f3b50a0fa33 -->
<details><summary>All 131 commands</summary>

| Command | What it does |
|---|---|
| `ddflow init` | create .ddflow/ in this repository |
| `ddflow phase` | add, list, complete or close a phase |
| `ddflow task` | add a task |
| `ddflow split` | split an item into sub-tasks in place, keeping its id and history |
| `ddflow resolve` | settle a CONTESTED item (rival adds or claims from two clones), on the record |
| `ddflow update` | change the fields of any record (task, phase, bug, lesson, research, decision, memory, session, rule… |
| `ddflow batch` | apply many item edits in one all-or-nothing transaction |
| `ddflow rename` | move an item to a new id (and phase), re-pointing every needs edge |
| `ddflow chore` | commit or approve chore files (no reviewer) |
| `ddflow agent-settings` | change a coding agent's settings file (hooks, MCP servers, permissions) with the operator's consent |
| `ddflow grant` | record or list the operator's grants (extra review rounds) |
| `ddflow approvals` | approval requests for operator-gated commands (a person answers) |
| `ddflow plan` | check a proposed plan, filed it PROPOSED, confirm it, or lint the whole open queue |
| `ddflow next` | what may start now (exit 2 = nothing ready or held, exit 1 = unknown --phase) |
| `ddflow claim` | lease an item + create its worktree (exit 3 = refused) |
| `ddflow heartbeat` | renew a lease |
| `ddflow release` | give up a lease |
| `ddflow wait` | sleep until an item (or anything) can be claimed; exit 2 = deadline, or waiting cannot help |
| `ddflow approve` | a PERSON clears (or rejects) a human-approval gate — no MCP equivalent |
| `ddflow gate` | run / record / inspect a gate |
| `ddflow complete` | finish an item (exit 3 = gates not satisfied) |
| `ddflow abandon` | stop work on an item without completing it |
| `ddflow remove` | take an item out of the queue (recorded, not erased) |
| `ddflow block` | see `ddflow block --help` |
| `ddflow unblock` | release a blocked item back into the queue (exit 2 = not blocked) |
| `ddflow merge` | merge an item's branch from the primary checkout |
| `ddflow pause` | step away from an item you hold: commit the work, leave a note, give it back |
| `ddflow stop` | leave: pause everything you hold, its work saved; lands nothing |
| `ddflow pr` | pull/merge requests: what reviewers did ([flow].integration = pr) |
| `ddflow version` | version tags: the next version, and cutting it |
| `ddflow promote` | environment branches: move work one step downstream ([flow].environments) |
| `ddflow flow` | how this project works: branching model, release lines, and every workflow choice with who made it |
| `ddflow brief` | budgeted session-start pack |
| `ddflow external` | dependencies on items in sibling repositories |
| `ddflow job` | long-running processes an item waits on: run, add, list, end |
| `ddflow memory` | operational facts about this machine/repo, shown at session start |
| `ddflow schedule` | recurring jobs and triggers (alias `ddflow jobs`): list, show, search, due; `ddflow job run` is the detached… |
| `ddflow lesson` | see `ddflow lesson --help` |
| `ddflow recall` | 'have we been here before?' — search decisions, lessons, research, bugs, tasks and past prompts at once |
| `ddflow similar` | 'is this already filed?' -- the existing bugs, tasks, lessons and other records most like a text, before you… |
| `ddflow dupes` | 'is anything filed twice?' -- the near-duplicate PAIRS already in the log, skipping pairs already linked or… |
| `ddflow link` | settle a near-duplicate pair: say how one record relates to another |
| `ddflow decision` | architectural decisions: record and consult |
| `ddflow rule` | project rules: add, edit, list, search, show, remove |
| `ddflow verify` | re-derive the claims behind a done task, or sweep them all (exit 1 = one fails) |
| `ddflow ci` | the CI parity gate: run the pre-push checks on the merge result |
| `ddflow onboard` | run an onboarding stage: one report, propose by default… |
| `ddflow status` | one answer to 'what is the state of this project?' |
| `ddflow research` | see `ddflow research --help` |
| `ddflow bug` | see `ddflow bug --help` |
| `ddflow session` | see `ddflow session --help` |
| `ddflow correct` | correct a wrongly recorded value, history kept |
| `ddflow record` | records of a data-declared kind: `record <kind> <verb> [id] [--set field=value]` |
| `ddflow replay` | reconstruct the decision history from the log |
| `ddflow recover` | find crashed agents' work; --all --plan triages it (exit 2 = nothing) |
| `ddflow progress` | work actually done, aggregated from the log |
| `ddflow loops` | circular references and runtime loops (exit 2 = none) |
| `ddflow cleanup` | classify ddflow worktrees/branches; --apply lands the safe ones, --force the rest |
| `ddflow doctor` | integrity + health check |
| `ddflow rebuild` | re-derive the index from the log |
| `ddflow render` | regenerate the human-readable views |
| `ddflow board` | see `ddflow board --help` |
| `ddflow show` | see `ddflow show --help` |
| `ddflow report` | the completion report of an item, from the log (shas, tests, gates, overrides) |
| `ddflow config` | print every knob, its value and its source |
| `ddflow upgrade` | what upgrading this project to the running ddflow would change (the plan; writes nothing; exit 0 up to date… |
| `ddflow export` | documents generated from the log: list, print, enable, disable, --diff, --check, --update |
| `ddflow bisect` | find which earlier test file makes a test fail only in full-suite order (exit 0 = found, 2 = nothing to… |
| `ddflow cadence` | which periodic passes are due (exit 2 = none) |
| `ddflow pins` | which text of an instruction file a test pins; or `pins regenerate` re-records stale pin files |
| `ddflow queue` | the merge queue: add an item, run the integrator, show the line, remove an entry |
| `ddflow tests` | the tests your change reaches, and a parallel command to run them (exit 2 = none) |
| `ddflow precommit` | propose a .pre-commit-config.yaml for this repository's stacks (writes nothing without --write) |
| `ddflow lanes` | the lane ledger: each agent's state; `lanes brief <lane>`, `lanes advise`, `lanes lead` |
| `ddflow vigil` | one compact health snapshot: bug severity counts, stale pins, active lanes, interrupted, pending approvals… |
| `ddflow health` | idle, stalled, unresponsive, locked, crashed and runaway lanes; `--run` is the periodic watchdog pass |
| `ddflow decide` | close a decide task: write its decision document from the record, land, complete |
| `ddflow completion` | activate, install or uninstall ddflow completion |
| `ddflow docs` | the mechanical documentation check: `docs check [--diff BASE]` |
| `ddflow metrics` | metrics from the log: cycle time, review rounds, waits; `forecast`, `retro <id>`, `skips` |
| `ddflow reviewers` | find, list and test cross-family reviewers |
| `ddflow review` | run the configured reviewer(s) over an item's diff |
| `ddflow adopt` | install ddflow into this project for one or more agents |
| `ddflow history` | one timeline of everything that happened (exit 2 = nothing) |
| `ddflow workflow` | the rules this project runs by, and how to change them (exit 1 = incoherent) |
| `ddflow help` | what ddflow is, what it can do, and the workflow (try: ddflow help workflow) |
| `ddflow import` | propose the existing project's work, lessons and decisions (exit 2 = nothing) |
| `ddflow companions` | companion MCP servers that serve the gates (exit 2 = a default one is missing) |
| `ddflow harness` | what each agent gets, at which fallback level, and what is broken |
| `ddflow model` | the model catalog: a row with its provenance |
| `ddflow prompts` | inspect and override the prompt templates |
| `ddflow hooks` | install/inspect the enforcement git hook and the Claude Code session hook |
| `ddflow mcp` | run the MCP stdio server over this repository |
| `ddflow search` | search tasks, phases, bugs, research, decisions, lessons, sessions, prompts, rules, skills, agents, jobs… |
| `ddflow identify` | who this shell is and which layer named it (declaring is `--agent` / DDFLOW_AGENT) |
| `ddflow list` | list tasks, phases, bugs, research notes, decisions, lessons or sessions (what `<kind> list` shows); `search… |
| `ddflow archdeps` | the external-dependency census: families, importing modules, home, violations |
| `ddflow away` | an away window: what agents may do without asking while you are away; plan, open, end, status |
| `ddflow changes` | what changed in the log since you last looked: rules, decisions, lessons; binding first |
| `ddflow checkpoint` | commit the event shards alone, mid-task, so a clone or pull sees the log |
| `ddflow constellation` | the manifest of sibling projects: list, add, edit, remove, history, sync |
| `ddflow delta` | what changed since a time: approvals, main, lanes, recovery, jobs, progress, new bugs, cost |
| `ddflow dispatch` | bounded dispatch@2 actions with exact calls, stable fingerprints and peer-safe refill |
| `ddflow suggest` | send a bounded change to the lease holder of an item, as a suggestion |
| `ddflow handoff` | print the handoff pack: queue, fleet, what to resume with its command, pending asks, schedules, directives… |
| `ddflow coordinator-report` | the hourly check in one bounded read |
| `ddflow lease` | the lease holders and how long each has been quiet (idle ones flagged); the holders of `lanes --coordinator` |
| `ddflow main` | is main green, red or unknown: the last verified sha, failing tests (known red / new), owner and fix task |
| `ddflow restart` | soft upgrade: reload this MCP server's code and re-bind its tools, keeping the connection |
| `ddflow kill` | hard upgrade: end this MCP server's process so your client respawns it fresh |
| `ddflow paths` | workflow-path variants: directly-follows, top variants, burst overlap, superseded passes, out-of-order |
| `ddflow perf` | perf of the host (fingerprint, measuring wrapper) and the perf report (window, filters, format) |
| `ddflow probe` | would an item's branch merge clean with main or a peer? (exit 1 = conflict, 2 = could not tell) |
| `ddflow procs` | processes ddflow started, their orphans; stop the orphans on request |
| `ddflow digest` | the operator queue: what waits on a person, as askable entries |
| `ddflow resources` | host capacity now: cpu, memory, pressure, disk, inodes, pids (null = unknown) |
| `ddflow roadmap` | see `ddflow roadmap --help` |
| `ddflow scan` | personal-data and payment-card scan: staged change, a range, or files (masked findings) |
| `ddflow pair` | a PERSON mints a one-time code for a named client with a role (`tokens redeem` spends it) |
| `ddflow tokens` | see `ddflow tokens --help` |
| `ddflow spawn` | plan a worker agent (--plan: starts nothing) or start one from an approved template, detached (--run)… |
| `ddflow stacks` | show the stack this repository resolves to and its build, smoke, lock-check and test commands |
| `ddflow status-report` | the periodic status report now, or only when it is due |
| `ddflow submodules` | git submodules: which exist, which are unusable in a tree, which an item's globs cross |
| `ddflow sync` | merge the item's recorded base into its branch when that is safe; --check only measures |
| `ddflow tree` | the dependency tree of phases, tasks and bugs: --item ID --up\|--down, --critical, --phase P; text, --json or… |
| `ddflow deps` | alias of `ddflow tree`: the dependency tree of phases, tasks and bugs |
| `ddflow verify-filed` | check what a report says was filed: ids or a manifest (kind, phase, needs, tags) against the state; OK… |
| `ddflow watch` | wait for a job, a file line, a process or a gate, renewing your leases; exit 2 = not yet (resume with the… |
| `ddflow waves` | print the dependency waves; --stamp writes the derived wave:N tags, --check exits 1 when they are stale |
| `ddflow work` | see `ddflow work --help` |

</details>
<!-- ddflow:end README/commands -->

`ddflow paths --match TEXT` keeps only items whose id contains `TEXT` (case-insensitive).
Its tables honour `[output].max_rows` and `[output].max_chars`; `--limit N` overrides the
row limit for one call, a truncated answer names the next `--cursor`, and `--full` lifts
both caps when `[output].allow_full` permits it. MCP `ddflow_view action=paths` and
`ddflow_paths` accept the equivalent `match`, `limit`, `cursor` and `full` arguments.

### Agent portability

One canonical driver, [`templates/drivers/implement-phase.md`](ddflow/templates/drivers/implement-phase.md),
plus a **delta** per agent covering only what genuinely differs: how iteration continues,
how to ask the operator, how to spawn a subagent, file-reference syntax.

Deltas rather than copies, for a measured reason: on the project this was extracted from,
a reworded per-agent duplicate of the driver silently accumulated three instructions that
were false at the time of writing while missing four gates the canonical file had gained.
A delta removes the surface that can drift instead of policing it.

Both surfaces are one implementation — the MCP server maps each tool onto the same
`cli.main()` call in-process, and two tests plus a demo step assert they cannot diverge.

Kilo follows that same path for every lane: start the standard `implement` MCP prompt in a
BACKGROUND `task` subagent, never as a foreground session goal in the operator's main
chat. The prompt performs the claimed item's work and continues to the next item. Parallel
work is multiple ordinary `implement` workers bounded by ddflow's scheduler and lane cap;
adoption installs no separate Kilo orchestrator agent or command. On upgrade from an
earlier adoption, delete the obsolete `.kilo/agent/ddflow-orchestrator.md` and
`.kilo/command/ddflow-wave.md`; `adopt` deliberately never deletes operator files.

<!-- ddflow:begin README/agents sha=e2e618d71adc -->
| Agent | Id | MCP config written by `adopt` | Hook style | Best level |
|---|---|---|---|---|
| Claude Code | `claude` | `.mcp.json` | claude | native hook |
| Codex CLI | `codex` | `.codex/config.toml` | claude | native hook |
| GitHub Copilot | `copilot` | `.github/mcp.json` | copilot | native hook |
| VS Code | `vscode` | `.vscode/mcp.json` | claude | native hook |
| Kilo | `kilo` | `.kilo/kilo.json` | plugin | plugin |
| Cursor | `cursor` | `.cursor/mcp.json` | cursor | native hook |
| Kimi Code | `kimi` | `.kimi-code/mcp.json` | claude | native hook |
| opencode | `opencode` | `opencode.json` | plugin | plugin |
| Z Code (GLM) (suspended) | `glm` | `.zcode/config.json` | not verified | nv |
| Qwen Code | `qwen` | `.qwen/settings.json` | claude | native hook |
| Google Antigravity | `antigravity` | `.agents/mcp_config.json` | antigravity | declared, not delivering |
| Devin | `devin` | `.devin/mcp_config.json` | claude | native hook |
| Qodo | `qodo` | `mcp.json` | not verified | nv |
| Tabnine | `tabnine` | `.tabnine/agent/settings.json` | gemini | native hook |
| Aider | `aider` | none | none | instruction text |
| Cline | `cline` | none | cline | declared, not delivering |
| Windsurf | `windsurf` | none | cascade | wired, not injected |
| Replit Agent | `replit` | none | not verified | nv |
| OpenHands | `openhands` | none | claude | native hook |
| Goose | `goose` | none | claude | wired, not injected |
| Sourcegraph Cody | `cody` | none | not verified | nv |
| dsh (DeepSeek Harness) | `dsh` | `.ddflow/harness/dsh.cordis.yml` | claude | native hook |
| Grok Build | `grok` | `.grok/config.toml` | claude | wired, not injected |
| Mistral Vibe | `vibe` | `.vibe/config.toml` | toml_hooks | wired, not injected |
| Hermes Agent (Nous Research) | `hermes` | none | claude | wired, not injected |

One row per `ddflow/harnesses/<id>.toml`; `ddflow harness show <id>` says what each agent gets, event by event. To add an agent see [`docs/ddflow/adding-a-harness.md`](docs/ddflow/adding-a-harness.md).
<!-- ddflow:end README/agents -->

A `ddflow session prompt` or `note` run without an id from an agent's shell goes to that shell's own conversation where the descriptor names a session variable (`[env] session_id`). opencode sets `OPENCODE_SESSION_ID` itself; Kilo sets none, so the project plugin from `ddflow hooks install --harness kilo` sets `KILO_SESSION_ID` (an older installed plugin needs that install again, after a person approves its new digest).

Delegating between agents: what each agent is as a worker ddflow starts, and as a master delegating to another (`ddflow spawn`, the `delegate` prompt).

<!-- ddflow:begin README/delegate sha=12094d93501e -->
| Agent | Id | Started as a worker by | Its own subagent call (as master) | Avoid |
|---|---|---|---|---|
| Claude Code | `claude` | supervised lane (`spawn --run`) | `Agent` | - |
| Codex CLI | `codex` | supervised lane (`spawn --run`) | `spawn_agent` (blocking not on record) | long work in its own `spawn_agent` call (blocking not on record): as master, prefer `ddflow spawn` |
| GitHub Copilot | `copilot` | supervised lane (`spawn --run`) | none on record | - |
| VS Code | `vscode` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| Kilo | `kilo` | supervised lane (`spawn --run`) | `task` (blocks the master) | long work in its own blocking `task` call: as master, delegate it through `ddflow spawn` |
| Cursor | `cursor` | headless argv (plan route `process`) | `Task` (blocks the master) | long work in its own blocking `Task` call: as master, delegate it through `ddflow spawn` |
| Kimi Code | `kimi` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| opencode | `opencode` | supervised lane (`spawn --run`) | `task` (blocks the master) | long work in its own blocking `task` call: as master, delegate it through `ddflow spawn` |
| Z Code (GLM) (suspended) | `glm` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| Qwen Code | `qwen` | supervised lane (`spawn --run`) | none on record | - |
| Google Antigravity | `antigravity` | printed brief (plan route `manual`) | `spawn of a concurrent session with a role and an initial prompt` (blocking not on record) | long work in its own `spawn of a concurrent session with a role and an initial prompt` call (blocking not on record): as master, prefer `ddflow spawn` |
| Devin | `devin` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| Qodo | `qodo` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| Tabnine | `tabnine` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| Aider | `aider` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| Cline | `cline` | printed brief (plan route `manual`) | `spawn_agent` (blocks the master) | long work in its own blocking `spawn_agent` call: as master, delegate it through `ddflow spawn` |
| Windsurf | `windsurf` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| Replit Agent | `replit` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| OpenHands | `openhands` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| Goose | `goose` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| Sourcegraph Cody | `cody` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| dsh (DeepSeek Harness) | `dsh` | printed brief (plan route `manual`) | none on record | expecting ddflow to start it: hand the brief to a person |
| Grok Build | `grok` | headless argv (plan route `process`) | `spawn_subagent` | an unsupervised run has no budget stop: record its result with the plan's `record` call |
| Mistral Vibe | `vibe` | headless argv (plan route `process`) | none on record | an unsupervised run has no budget stop: record its result with the plan's `record` call |
| Hermes Agent (Nous Research) | `hermes` | supervised lane (`spawn --run`) | `delegate_task` (blocks the master) | long work in its own blocking `delegate_task` call: as master, delegate it through `ddflow spawn` |

Any agent is the master the same way: the `delegate` prompt (MCP prompt, `ddflow prompts get delegate`, and the `ddflow-delegate` skill `adopt` writes into each agent's skills directory) starts with `ddflow spawn --plan --master auto`, which picks the route for this pair.
<!-- ddflow:end README/delegate -->

When the caller's session exposes `collaboration.spawn_agent`, a Codex-to-Codex plan can use
`--native-tool collaboration.spawn_agent` (`native_tool` over MCP). The default route order
prefers the verified background native call over an approved supervised template. The worker
claims its ddflow item under its own identity and uses the worktree returned by the claim.
See [the spawn plan guide](docs/ddflow/spawn-plan.md).

`ddflow harness record <id>` turns one live session into the payload fixtures the conformance suite replays; a tier-2 agent has a checklist a person walks under `docs/ddflow/agents/checklist/`.

CI, Make or a human need no row: the CLI is complete on its own.

`review triage` takes one `--gate` per call. The comma-joined review selector
`--gate rubber_duck,critic` is explicitly refused with the individual-gate alternatives,
rather than looked up as a literal gate name. For a finding shared by a combined review,
triaging either individual gate once mirrors the verdict to the other gate automatically.
A glob such as `tests/test_x_*.py` is not a test reference; use a concrete `path::node`,
a test name defined under `tests/`, or report the command that was run (between backticks
for a refutation).

To triage several recorded findings in one CLI process, pass a JSON list to
`ddflow review triage <item> --gate <gate> --batch findings.json` (use `--batch -` for
stdin). Each entry carries `finding` (its number or digest prefix), `verdict`
(`refuted` or `confirmed`) and `probe`, plus optional `replace: true`. The default cap
is 100 entries; adjust it with `--batch-limit N`. A malformed entry or an over-cap
batch records nothing. Otherwise each valid entry runs through the ordinary triage
path; per-entry refusals are named and make the call fail without discarding accepted
verdicts.

---

### All MCP tools

The table is generated from the tool registry itself (`uv run python -m
ddflow.surfaces.tool_table README.md` rewrites it, and refuses a table edited by hand unless
given `--force`) and a test fails when it differs, so its count, groups and tiers cannot
drift. The groups are the ones `ddflow help` prints.

<!-- ddflow:begin README/tools sha=4723a412281b -->
**Profiles** (`[mcp].tools`; nothing a profile hides is removed: every tool and every old name stays callable):

- `lean` (17 tools): the default (`[mcp].tools = auto`): the 9 hot singles and 7 families, plus `ddflow_companions`
- `families` (24 tools): every family beside the hot singles
- `hot+families` (36 tools): the 12 most called direct tools as well
- `core`, `standard` and `all`: the flat tiers, every tool by its own name

**Families**: one tool with an `action`; the old tool name keeps working as a hidden alias, said once per session:

- `ddflow_gate` (9 actions): `status` (was `ddflow_gate_status`), `list` (was `ddflow_gate_list`), `run` (was `ddflow_gate_run`), `record` (was `ddflow_gate_record`), `verify` (was `ddflow_gate_verify`), `skip` (was `ddflow_gate_skip`), `ci` (was `ddflow_ci`), `tests` (was `ddflow_tests`), `cancel` (was `ddflow_gate_cancel`)
- `ddflow_view` (34 actions): `queue` (was `ddflow_queue`), `board` (was `ddflow_board`), `progress` (was `ddflow_progress`), `loops` (was `ddflow_loops`), `status` (was `ddflow_status`), `render` (was `ddflow_render`), `list` (was `ddflow_list`), `history` (was `ddflow_history`), `cadence` (was `ddflow_cadence`), `pins` (was `ddflow_pins`), `lanes` (was `ddflow_lanes`), `metrics` (was `ddflow_metrics`), `health` (was `ddflow_health`), `docs` (was `ddflow_docs`), `archdeps` (was `ddflow_archdeps`), `changes` (was `ddflow_changes`), `delta` (was `ddflow_delta`), `dispatch` (was `ddflow_dispatch`), `handoff` (was `ddflow_handoff`), `vigil` (was `ddflow_vigil`), `coordinator_report` (was `ddflow_coordinator_report`), `paths` (was `ddflow_paths`), `perf` (was `ddflow_perf`), `procs` (was `ddflow_procs`), `digest` (was `ddflow_digest`), `resources` (was `ddflow_resources`), `roadmap` (was `ddflow_roadmap_review`), `rules_inventory` (was `ddflow_rule_inventory`), `scan` (was `ddflow_scan`), `stacks` (was `ddflow_stacks`), `submodules` (was `ddflow_submodules`), `tree` (was `ddflow_tree`), `waves` (was `ddflow_waves`), `phase_status` (was `ddflow_phase_status`)
- `ddflow_reviewers` (10 actions): `pr_sync` (was `ddflow_pr_sync`), `pr_status` (was `ddflow_pr_status`), `pr_threads` (was `ddflow_pr_threads`), `companions` (was `ddflow_companions`), `companions_verify` (was `ddflow_companions_verify`), `companions_add` (was `ddflow_companions_add`), `detect` (was `ddflow_reviewers_detect`), `list` (was `ddflow_reviewers_list`), `review` (was `ddflow_review`), `review_triage` (was `ddflow_review_triage`)
- `ddflow_ship` (5 actions): `version_show` (was `ddflow_version_show`), `version_cut` (was `ddflow_version_cut`), `promote_add` (was `ddflow_promote_add`), `promote_deployed` (was `ddflow_promote_deployed`), `promote_status` (was `ddflow_promote_status`)
- `ddflow_workflow` (7 actions): `flow_show` (was `ddflow_flow_show`), `flow_choose` (was `ddflow_flow_choose`), `show`, `pipeline` (was `ddflow_workflow_pipeline`), `gate` (was `ddflow_workflow_gate`), `drop` (was `ddflow_workflow_drop`), `state` (was `ddflow_workflow_state`)
- `ddflow_task` (16 actions): `phase_add` (was `ddflow_phase_add`), `split` (was `ddflow_split`), `add` (was `ddflow_task_add`), `research_add` (was `ddflow_research_add`), `cleanup` (was `ddflow_cleanup`), `update` (was `ddflow_update`), `remove` (was `ddflow_remove`), `resolve` (was `ddflow_resolve`), `phase_close` (was `ddflow_phase_close`), `batch` (was `ddflow_batch`), `fold` (was `ddflow_task_fold`), `rename` (was `ddflow_rename`), `phase_complete` (was `ddflow_phase_complete`), `phase_lift` (was `ddflow_phase_lift`), `correct` (was `ddflow_correct`), `schedule` (was `ddflow_schedule`)
- `ddflow_memory` (11 actions): `lesson_verify` (was `ddflow_lesson_verify`), `lesson_add` (was `ddflow_lesson_add`), `lesson_search` (was `ddflow_lesson_search`), `recall` (was `ddflow_recall`), `similar` (was `ddflow_similar`), `dupes` (was `ddflow_dupes`), `link` (was `ddflow_link`), `add` (was `ddflow_memory_add`), `list` (was `ddflow_memory_list`), `forget` (was `ddflow_memory_forget`), `lesson_show` (was `ddflow_lesson_show`)
- `ddflow_bug` (11 actions): `fixed` (was `ddflow_bug_fixed`), `invalid` (was `ddflow_bug_invalid`), `found` (was `ddflow_bug_found`), `file_tasks` (was `ddflow_bug_file_tasks`), `search` (was `ddflow_bug_search`), `dedupe` (was `ddflow_bug_dedupe`), `status` (was `ddflow_bug_status`), `duplicate` (was `ddflow_bug_duplicate`), `stopped_failing` (was `ddflow_bug_stopped_failing`), `reopen`, `tag`
- `ddflow_doctor` (10 actions): `recover` (was `ddflow_recover`), `replay` (was `ddflow_replay`), `rebuild` (was `ddflow_rebuild`), `verify` (was `ddflow_verify`), `verify_filed` (was `ddflow_verify_filed`), `bisect` (was `ddflow_bisect`), `hooks` (was `ddflow_hooks`), `check`, `precommit` (was `ddflow_precommit`), `record` (was `ddflow_record`)
- `ddflow_admin` (15 actions): `onboard` (was `ddflow_onboard`), `import` (was `ddflow_import`), `import_verify` (was `ddflow_import_verify`), `prompts` (was `ddflow_prompts`), `upgrade` (was `ddflow_upgrade`), `export` (was `ddflow_export`), `setup` (was `ddflow_setup`), `configure` (was `ddflow_configure`), `external_sync` (was `ddflow_external_sync`), `checkpoint` (was `ddflow_checkpoint`), `constellation` (was `ddflow_constellation`), `restart` (was `ddflow_restart`), `kill` (was `ddflow_kill`), `spawn` (was `ddflow_spawn`), `sync` (was `ddflow_sync`)
- `ddflow_decision` (5 actions): `add` (was `ddflow_decision_add`), `list` (was `ddflow_decision_list`), `applicable` (was `ddflow_decision_applicable`), `supersede` (was `ddflow_decision_supersede`), `show` (was `ddflow_decision_show`)
- `ddflow_session` (12 actions): `note` (was `ddflow_session_note`), `end` (was `ddflow_session_end`), `prompt` (was `ddflow_session_prompt`), `start` (was `ddflow_session_start`), `ask` (was `ddflow_session_ask`), `asks` (was `ddflow_session_asks`), `withdraw` (was `ddflow_session_withdraw`), `away` (was `ddflow_away`), `message` (was `ddflow_session_message`), `inbox` (was `ddflow_session_inbox`), `work` (was `ddflow_work_path`), `assign`
- `ddflow_lease` (10 actions): `abandon` (was `ddflow_abandon`), `release` (was `ddflow_release`), `wait` (was `ddflow_wait`), `block` (was `ddflow_block`), `unblock` (was `ddflow_unblock`), `suggest` (was `ddflow_suggest`), `pause` (was `ddflow_pause`), `stop` (was `ddflow_stop`), `probe` (was `ddflow_probe`), `watch` (was `ddflow_watch`)
- `ddflow_job` (5 actions): `run` (was `ddflow_job_run`), `add` (was `ddflow_job_add`), `list` (was `ddflow_job_list`), `end` (was `ddflow_job_end`), `status_report` (was `ddflow_status_report`)
- `ddflow_rule` (7 actions): `add` (was `ddflow_rule_add`), `list` (was `ddflow_rule_list`), `search` (was `ddflow_rule_search`), `edit` (was `ddflow_rule_edit`), `remove` (was `ddflow_rule_remove`), `sync` (was `ddflow_rule_sync`), `show` (was `ddflow_rule_show`)

<details><summary>All 173 MCP tools by their own name (the flat list): 35 in the `core` tier, 59 more in `standard`, 79 more in `all`</summary>

| Group | Tool | Tier | What it does |
|---|---|---|---|
| Setting up | `ddflow_companions` | core | Which companion MCP servers serve this project's gates, which are installed, which an agent launches. |
| Setting up | `ddflow_companions_add` | all | WRITES the agent config: registers companion MCP servers that are ALREADY installed (exit 3 for one that is… |
| Setting up | `ddflow_companions_verify` | all | Launch MCP companions and require a JSON-RPC answer to `initialize`. |
| Setting up | `ddflow_configure` | standard | Read or write .ddflow/config.toml (WRITES). |
| Setting up | `ddflow_constellation` | all | Manifest of sibling projects (.ddflow/constellation.toml): verb list, add, edit, remove, history, sync. |
| Setting up | `ddflow_hooks` | all | Inspect or install the enforcement git hook — the one layer of this workflow that does not depend on the… |
| Setting up | `ddflow_identify` | core | Declare an identity before writes. |
| Setting up | `ddflow_onboard` | standard | The onboarding stages in one call: status (standing drift report), preflight, legacy, memory, test-gate… |
| Setting up | `ddflow_precommit` | all | A .pre-commit-config.yaml proposed for THIS repository: its stacks (Python, shell, Docker, JS, Go, Rust… |
| Setting up | `ddflow_prompts` | all | Inspect the prompt templates this project uses and where each comes from (shipped, project override, or… |
| Setting up | `ddflow_rule_add` | standard | Add a project rule; duplicate-checked like every add (answer new \| extends:ID \| duplicate_of:ID \| related:ID). |
| Setting up | `ddflow_rule_edit` | standard | Change fields of an existing rule; omitted fields stay. |
| Setting up | `ddflow_rule_inventory` | all | Read-only inventory of the native rule, cross-agent and command files: per file which agents load it and… |
| Setting up | `ddflow_rule_list` | standard | List the project's rules, filtered by tag or scope: what governs the current work. |
| Setting up | `ddflow_rule_remove` | standard | Delete a rule file and regenerate the DDFLOW.md manifest. |
| Setting up | `ddflow_rule_search` | core | Search rules by title or content, ranked by relevance, for an area or topic. |
| Setting up | `ddflow_rule_show` | core | One rule with all its metadata: title, content, tags, scope, priority, globs, timestamps. |
| Setting up | `ddflow_rule_sync` | standard | Sync rule files with the log: record hand edits and new files, restore missing ones. |
| Setting up | `ddflow_setup` | core | Install ddflow into this repository: creates .ddflow/, writes the driver and the AGENTS.md section, and… |
| The rules this project runs by | `ddflow_flow_choose` | all | Record a workflow choice for this project, attributed to you, with a reason the next agent will read. |
| The rules this project runs by | `ddflow_flow_show` | standard | How THIS project works: its branching model, release lines, and every workflow choice (model, integration… |
| The rules this project runs by | `ddflow_workflow` | all | The rules THIS project runs by, in one answer: the gates every task and phase passes in order, the… |
| The rules this project runs by | `ddflow_workflow_drop` | all | Take a gate out of every pipeline -- task, phase and promotion -- and out of `required`, so it does not… |
| The rules this project runs by | `ddflow_workflow_gate` | all | Define or change one gate, optionally in a pipeline. |
| The rules this project runs by | `ddflow_workflow_pipeline` | all | Set the ordered list of gates a task or a phase must pass. |
| The rules this project runs by | `ddflow_workflow_state` | standard | One-call project overview: workflow, rules, decisions, active work, queue and bugs with names and… |
| Shaping the work | `ddflow_correct` | all | Correct a value recorded wrongly in a bug, lesson, research note, decision, memory, session, task or phase… |
| Shaping the work | `ddflow_external_sync` | all | Observe the items in SIBLING repositories that this queue depends on (`needs = ['run_nemo_run:132.D']`… |
| Shaping the work | `ddflow_import` | all | For a project that ALREADY HAS HISTORY and is adopting ddflow now: reads its todo checklists, lessons… |
| Shaping the work | `ddflow_import_verify` | all | Was this project's history imported, is that still true, and did anyone FINISH it? |
| Shaping the work | `ddflow_phase_add` | standard | Add a phase to the queue. |
| Shaping the work | `ddflow_phase_close` | all | Close a phase whose every task is done or abandoned, without a phase gate pipeline. |
| Shaping the work | `ddflow_phase_complete` | all | Retire a phase this project worked whose every task is done or abandoned, for a person directly and for an… |
| Shaping the work | `ddflow_phase_lift` | all | Remove ONE edge from an item's needs on purpose: a --reason is required, a decision and a… |
| Shaping the work | `ddflow_phase_status` | standard | Phase name, state, done/ready/total, blocked count, and the first ready upstream dependency that would… |
| Shaping the work | `ddflow_remove` | standard | Take an item out of the queue. |
| Shaping the work | `ddflow_resolve` | standard | Settle a CONTESTED item: two clones each added the same id with different content, or each claimed it, and a… |
| Shaping the work | `ddflow_split` | standard | Split an item into sub-tasks IN PLACE when the work turns out to be two things -- the moment you discover… |
| Shaping the work | `ddflow_task_add` | core | Add a task to a phase. |
| Shaping the work | `ddflow_task_fold` | all | Fold the duplicate `dup` into the survivor `keep` in one transaction: dup's body is appended to keep's, its… |
| Shaping the work | `ddflow_update` | core | Change a record's fields; id may be kind:id. |
| Shaping the work | `ddflow_batch` | all | Apply many field edits in ONE locked transaction: a JSON array of {id, needs, add_needs, remove_needs, tags… |
| Shaping the work | `ddflow_rename` | all | Re-file the unclaimed task `old` as `new` (under `parent` when given): title, body, globs, resources, tags… |
| Shaping the work | `ddflow_schedule` | all | Scheduled jobs. |
| Doing the work | `ddflow_abandon` | standard | Stop work on an item without completing it, with a reason. |
| Doing the work | `ddflow_block` | standard | Mark an item blocked on something outside the queue — a decision, an upstream outage, an operator question. |
| Doing the work | `ddflow_claim` | core | Lease an item and create its isolated git worktree. |
| Doing the work | `ddflow_complete` | core | Finish an item. |
| Doing the work | `ddflow_heartbeat` | core | Renew the lease on an item. |
| Doing the work | `ddflow_job_add` | all | Register a long-running process you started some other way (torchrun, a launcher script), by pid, while it… |
| Doing the work | `ddflow_job_end` | all | Record that a job ended and how. |
| Doing the work | `ddflow_job_list` | all | Long-running jobs and their LIVE status: running, exited (with the exit code its log recorded), gone… |
| Doing the work | `ddflow_job_run` | all | Launch a LONG-RUNNING command for an item (a training run, a data generation, a model server) detached in… |
| Doing the work | `ddflow_next` | core | What may be started RIGHT NOW, and why the rest may not. |
| Doing the work | `ddflow_pause` | standard | Step away from an item you hold without finishing it: uncommitted work is committed on its branch (never… |
| Doing the work | `ddflow_release` | standard | Give up a lease without completing the item — when you are handing off, stopping, or recovering someone… |
| Doing the work | `ddflow_stop` | standard | Run before ending for ANY reason: tokens running out, compaction, end of turn, a person's stop. |
| Doing the work | `ddflow_unblock` | standard | Release a BLOCKED item -- and every blocked item beneath it -- back into the queue, so `next` can offer them… |
| Doing the work | `ddflow_wait` | core | Sleep until an item can be claimed (or, with no item, until anything is ready) and return the moment it can. |
| Doing the work | `ddflow_away` | all | Operator's away window: plan, open (asks the operator; `approval`=answered question opens), end, status. |
| Doing the work | `ddflow_checkpoint` | standard | Commit .ddflow/events (and the blobs they name) and nothing else, without finishing an item. |
| Doing the work | `ddflow_dispatch` | all | Return the bounded, actor-neutral dispatch@2 action stream: recover, complete, resume, verify… |
| Doing the work | `ddflow_perf` | all | Perf data about where ddflow runs. |
| Doing the work | `ddflow_probe` | standard | Conflict probe: runs `git merge-tree --write-tree` between an item's branch and main (default) or another… |
| Doing the work | `ddflow_spawn` | all | Plan (plan=true) or start (run=true, template, item) a worker agent; verb=status\|wait\|stop\|resume with lane… |
| Doing the work | `ddflow_suggest` | standard | Suggest a change to the agent that holds the item's lease: cut your patch onto their tip (commit-tree… |
| Doing the work | `ddflow_sync` | standard | Merge the item's recorded base branch into its worktree branch (never rebase) when safe: refuses with… |
| Doing the work | `ddflow_watch` | all | Wait for ONE thing and return what happened, renewing your leases meanwhile: a job (job: exit status), a… |
| Gates and review | `ddflow_ci` | standard | CI parity: the pre-push checks on the branch merged with the base (run) or what would run (status). |
| Gates and review | `ddflow_gate_cancel` | all | End YOUR OWN live gate run (a superseded ci, say) so it frees its suite slot. |
| Gates and review | `ddflow_gate_list` | standard | The gates this project defines; with refuted=true, every gate passed ON REFUTATION, to spot-check. |
| Gates and review | `ddflow_gate_record` | core | Record the outcome of a gate you performed (research, a review, a bug hunt). |
| Gates and review | `ddflow_gate_run` | core | Execute a command gate (tests, linters) and record the result. |
| Gates and review | `ddflow_gate_skip` | core | Skip a gate ON THE RECORD, with a mandatory reason: the auditable escape hatch. |
| Gates and review | `ddflow_gate_status` | core | Where an item stands in its quality pipeline, which gate is next, and the instruction for that gate. |
| Gates and review | `ddflow_gate_verify` | core | Break what a gate guards and require it to NOTICE: applies each mutation registered on the gate, runs it… |
| Gates and review | `ddflow_pins` | all | BEFORE rewording an instruction file (rulebook, driver, AGENTS.md, CLAUDE.md, prompt template): which of its… |
| Gates and review | `ddflow_review` | core | Run the configured cross-family reviewer over an item's diff and record the result: the critic gate… |
| Gates and review | `ddflow_review_triage` | standard | Triage ONE recorded finding: refuted (probe proves false) or confirmed (probe names fix/test). |
| Gates and review | `ddflow_reviewers_detect` | all | Probe well-known local ports for an OpenAI-compatible model server (ollama, vLLM, LM Studio, llama.cpp… |
| Gates and review | `ddflow_reviewers_list` | standard | Show the configured reviewers, their families and which gates they serve. |
| Gates and review | `ddflow_tests` | standard | AFTER EACH CHANGE: `run` the tests your change reaches; without it, list them and their command. |
| Landing it | `ddflow_cleanup` | standard | Report worktrees and branches; apply removes the safe ones, force moves the rest to salvage. |
| Landing it | `ddflow_merge` | core | Land an item's branch without ever switching a checkout's branch. |
| Landing it | `ddflow_pr_status` | standard | Every item's pull request as last recorded — review, checks, target, rounds of changes and when it was last… |
| Landing it | `ddflow_pr_sync` | core | Ask the forge (GitHub/GitLab) what reviewers did with every request in REVIEW and record it: a merged… |
| Landing it | `ddflow_pr_threads` | standard | An item's review threads, read live from the forge. |
| Landing it | `ddflow_promote_add` | all | File a PROMOTION to an environment branch ([flow].environments): a task that merges the branch immediately… |
| Landing it | `ddflow_promote_deployed` | all | Record the sha a deploy put LIVE in an environment (from the deploy hook); promote_status then shows what… |
| Landing it | `ddflow_promote_status` | all | Each environment: head, commits behind its upstream, open promotion, auto_promote, and the live (deployed)… |
| Landing it | `ddflow_queue` | standard | Merge queue. |
| Landing it | `ddflow_version_cut` | all | Tag the next version. |
| Landing it | `ddflow_version_show` | standard | The current version (highest `<tag_prefix>X.Y.Z` tag reachable from the release branch), the next one, the… |
| What the project remembers | `ddflow_bug_dedupe` | standard | Cluster the OPEN bugs that describe one root cause under different wordings (symptom + root-cause matching… |
| What the project remembers | `ddflow_bug_duplicate` | standard | Close the open bug `id` as a duplicate of `of`, which must already be FIXED with a regression test: the link… |
| What the project remembers | `ddflow_bug_file_tasks` | all | File the fix task of ONE open bug that has none (`id`), or of every such bug (`all`: one-shot after an… |
| What the project remembers | `ddflow_bug_fixed` | core | Close a bug. |
| What the project remembers | `ddflow_bug_found` | core | Report a bug the moment you find it, BEFORE fixing it. |
| What the project remembers | `ddflow_bug_invalid` | core | Close a bug as a FALSE finding -- nothing was broken, so nothing was fixed. |
| What the project remembers | `ddflow_bug_search` | standard | Case-insensitive full-text search over every recorded bug's summary, title, scope, globs and tags. |
| What the project remembers | `ddflow_bug_status` | standard | How many bugs are open, counted by severity (critical/high/medium/low/unset), and how many of them are… |
| What the project remembers | `ddflow_bug_stopped_failing` | standard | Close the bug `id` as: failed at one commit, passes at another, no fix identified. |
| What the project remembers | `ddflow_decision_add` | core | Record an architectural decision so the project stays consistent and the reasoning survives: HOW the… |
| What the project remembers | `ddflow_decision_applicable` | standard | The architectural decisions that govern a specific item's declared files. |
| What the project remembers | `ddflow_decision_list` | standard | Every architectural decision in force. |
| What the project remembers | `ddflow_decision_show` | standard | Read ONE architectural decision in full — its context, what was decided, the consequences, and what was… |
| What the project remembers | `ddflow_decision_supersede` | standard | Mark a decision replaced by a newer one. |
| What the project remembers | `ddflow_dupes` | standard | 'IS ANYTHING FILED TWICE?' -- the near-duplicate PAIRS already in the log, skipping pairs already linked or… |
| What the project remembers | `ddflow_lesson_add` | core | Record a lesson so it is never re-learned. |
| What the project remembers | `ddflow_lesson_search` | standard | Search past lessons by relevance (BM25). |
| What the project remembers | `ddflow_lesson_show` | standard | Read ONE lesson in full by its id — its rule, why and how. |
| What the project remembers | `ddflow_lesson_verify` | all | Re-scan every lesson that declared a code `pattern` and report the sites where it has REAPPEARED. |
| What the project remembers | `ddflow_link` | standard | Settle a near-duplicate pair: say how record `subject` relates to record `target`. |
| What the project remembers | `ddflow_memory_add` | standard | Remember ONE operational fact about this machine, repository or working state ('this box has 8 H200s', 'use… |
| What the project remembers | `ddflow_memory_forget` | all | Stop believing a memory that is no longer true. |
| What the project remembers | `ddflow_memory_list` | standard | The project's operational memories, newest first -- or ranked against `query`. |
| What the project remembers | `ddflow_recall` | core | 'HAVE WE BEEN HERE BEFORE?' -- one search across decisions, lessons, research verdicts, memories, past bugs… |
| What the project remembers | `ddflow_record` | all | Records of a data kind (risk, vendor ...). |
| What the project remembers | `ddflow_research_add` | standard | Record a research finding. |
| What the project remembers | `ddflow_session_ask` | all | File an approval request for a gated command (complete --force, gate skip, claim --force ...); returns its… |
| What the project remembers | `ddflow_session_asks` | all | Your own approval requests and their state (pending, approved, spent). |
| What the project remembers | `ddflow_session_end` | core | Close a session with a summary another reader can use to understand its outcome. |
| What the project remembers | `ddflow_session_inbox` | all | Pick up a local inbox notice, inspect a receipt, or acknowledge pickup. |
| What the project remembers | `ddflow_session_message` | all | Queue a fenced notice for a verified session, lane, or legacy agent. |
| What the project remembers | `ddflow_session_note` | core | Record a session note. |
| What the project remembers | `ddflow_session_prompt` | core | Record the operator's prompt once per turn, with secrets redacted before writing. |
| What the project remembers | `ddflow_session_start` | core | Open a provenance session and optionally register a local inbox. |
| What the project remembers | `ddflow_session_withdraw` | all | Take back your own approval request while it waits (the asker only). |
| What the project remembers | `ddflow_similar` | core | 'IS THIS ALREADY FILED?' -- the existing records most like a text, BEFORE you file a bug, task, lesson or… |
| What the project remembers | `ddflow_work_path` | all | A lane's or item's work dir, made if missing (default yours); all=true lists. |
| Looking at it | `ddflow_board` | standard | The whole work queue as a readable board, with the critical path. |
| Looking at it | `ddflow_brief` | core | START HERE every session. |
| Looking at it | `ddflow_docs` | all | Documentation, read-only. |
| Looking at it | `ddflow_export` | all | Documents from the log (roadmap, bugs, status, worklog, sessions, decisions, rules, changelog). |
| Looking at it | `ddflow_health` | all | Watchdog: idle, stalled, unresponsive, locked, crashed, runaway lanes and their fixes; run=true corrects per… |
| Looking at it | `ddflow_history` | standard | ONE timeline of everything that happened: claims, releases, gates, bugs, decisions, lessons, completions. |
| Looking at it | `ddflow_lanes` | all | Show each lane's harness, item, heartbeat and state. |
| Looking at it | `ddflow_list` | standard | Read-only lists, newest first, 25 rows unless `limit` (0 = the most: 1000, search 200); a cut says so. |
| Looking at it | `ddflow_metrics` | all | Metrics derived from the event log, read-only. |
| Looking at it | `ddflow_progress` | standard | What work has ACTUALLY been done, aggregated from the event log: attempts per item, wall-clock held, gate… |
| Looking at it | `ddflow_render` | standard | Regenerate the human-readable markdown views (queue, lessons, the one-paragraph lessons summary, research)… |
| Looking at it | `ddflow_show` | core | Everything known about one item (state, needs, globs, lease, worktree, every gate's outcome with evidence)… |
| Looking at it | `ddflow_status` | core | The state of the whole project in one answer: how many tasks are done and which, what is in flight and who… |
| Looking at it | `ddflow_status_report` | all | The [status_report] sections and checklist since the last report; waiting on a person first. |
| Looking at it | `ddflow_verify` | standard | Re-check a done task's claims; fails if one does not hold. |
| Looking at it | `ddflow_verify_filed` | all | Read back the records a report claims were filed; name each gap. |
| Looking at it | `ddflow_vigil` | all | One compact health snapshot in one pass: open bugs by severity + fixed in the window, stale pins, active… |
| When something is wrong | `ddflow_bisect` | all | Which earlier test file makes `victim` fail only in full-suite order? |
| When something is wrong | `ddflow_cadence` | all | Which periodic whole-repo passes are due — integration tests, architecture review, mutation testing, dedupe… |
| When something is wrong | `ddflow_doctor` | standard | Integrity and health check: log corruption, dependency cycles, unknown dependencies, orphaned worktrees… |
| When something is wrong | `ddflow_loops` | all | Detect circular references and runtime loops: dependency cycles, an item claimed and given up over and over… |
| When something is wrong | `ddflow_rebuild` | all | Re-derive the search index from the event log. |
| When something is wrong | `ddflow_recover` | standard | Find work left behind by a crashed agent: expired leases, orphaned worktrees, items stuck running. |
| When something is wrong | `ddflow_replay` | all | Reconstruct the project's whole decision history from the log: every operator prompt in order, every… |
| When something is wrong | `ddflow_upgrade` | all | What upgrading to the running ddflow would change, by category; operator-set values need `confirm`. |
| When something is wrong | `ddflow_kill` | all | Hard end of this ddflow MCP server: the process dies after the call is answered and your client respawns it… |
| When something is wrong | `ddflow_restart` | all | Reload this ddflow MCP server's code and re-bind its tools WITHOUT an agent restart: over MCP the server… |
| Reading the queue | `ddflow_digest` | all | The operator queue in one fold: every thing waiting on a person to act — pending approval requests… |
| Reading the queue | `ddflow_waves` | all | Dependency waves of the open queue: wave 0 = no open prerequisite (task-level or inherited from a phase)… |
| Reading the queue | `ddflow_changes` | all | Records changed since you last looked, including milestones and exits for lanes you started. |
| Reading the queue | `ddflow_coordinator_report` | all | The hourly check in under 60 lines: lanes, main, approvals, running gates, new bugs, merges. |
| Reading the queue | `ddflow_delta` | all | One call for what changed since a time, as named sections (data for a template, short text for a person)… |
| Reading the queue | `ddflow_handoff` | all | One screen a fresh lead session restarts the fleet from, derived from the log when asked (nothing is… |
| Reading the queue | `ddflow_resources` | all | Host capacity now: cpu, memory, pressure, disk, inodes, pids; null is unknown. |
| Reading the queue | `ddflow_roadmap_review` | all | Roadmap review: run it, or see the op argument for the verbs. |
| Reading the queue | `ddflow_stacks` | all | Resolve this repository against the stack table (shipped ddflow/templates/stacks/*.toml plus the project's… |
| Reading the queue | `ddflow_tree` | all | Dependency tree: item+view=up\|down\|critical, or phase; depth, state, tag bound it. |
| Help | `ddflow_help` | core | Describe ddflow, its workflow and capabilities. |
| view | `ddflow_archdeps` | standard | The external-dependency census as a read-only report: every dependency family (third-party packages and the… |
| view | `ddflow_paths` | all | The workflow-path variant lens over the event log: the directly-follows gate graph with median gaps, the top… |
| view | `ddflow_procs` | all | Process ledger: processes ddflow started and recorded (boot, pid, start time, owner). |
| view | `ddflow_scan` | all | Scan for personal data and payment data (cards with Luhn and issuer checks, IBANs, national ids with… |
| view | `ddflow_submodules` | all | The repository's git submodules (`.gitmodules` entries and index gitlinks), which of them are not… |

</details>
<!-- ddflow:end README/tools -->

---

### All knobs

The table of every knob (its default and, for an enumerated knob, its values) is generated from
the knob declarations and lives in the configuration guide, so a new knob never grows this
file: [All knobs](docs/guide/configuration.md#all-knobs). `ddflow config --explain` prints any
one of them with its doc.


---

---

## Documentation index

| Document | Contents |
|---|---|
| [docs/guide/](docs/guide/) | The reference the README used to hold, one file per audience: [workflow](docs/guide/workflow.md), [adoption](docs/guide/adoption.md), [contributing](docs/guide/contributing.md), [cli-mcp](docs/guide/cli-mcp.md), [configuration](docs/guide/configuration.md), [customisation](docs/guide/customisation.md), [knowledge](docs/guide/knowledge.md), [upgrading](docs/guide/upgrading.md), [parallelism](docs/guide/parallelism.md), [gitflow](docs/guide/gitflow.md) |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | The event-log inversion, ordering, concurrency, module map, what is deliberately absent |
| [docs/RESEARCH.md](docs/RESEARCH.md) | Twelve research questions with probes, measured output and verdicts; the self-found bug catalogue, the 2026-09-24 review pass (R10), the importer against a real 400-day corpus (R11), and what the MCP spec is worth for a mutating tool (R12) |
| [docs/RECOVERY.md](docs/RECOVERY.md) | Operator runbook: crashes, corruption, divergence, full reconstruction |
| [docs/HANDOFF.md](docs/HANDOFF.md) | History: the 2026-09-27 hand-off between sessions (the integration branch, what stopped where). Not current: the live state is `ddflow brief` |
| [docs/BACKLOG.md](docs/BACKLOG.md) | History: the findings accepted but not fixed in the first build; migrated into the queue on 2026-09-28, where `ddflow list` is the live view |
| [templates/drivers/implement-phase.md](ddflow/templates/drivers/implement-phase.md) | The canonical agent-agnostic driver |
| [templates/drivers/deltas/](ddflow/templates/drivers/deltas/) | Per-agent deltas: Claude, Codex, Copilot, Kilo, Cursor |
| [probes/](probes/) | Runnable probes behind the research verdicts |
