# Parity backfill: the P-<agent> phases for the 25 shipped agents, to file after review

Task `PAR-backfill-tasks`. Evidence: research `R-agent-parity-contract` (THEORETICAL — one contract
can make every supported agent reach function parity in both directions), the shipped descriptors
(`ddflow/harnesses/*.toml`, 25 files), read through `ddflow.services.parity.answers` (PAR-answers) and
`ddflow.services.parity.gap_tasks` (PAR-gap-tasks). This file is the record the operator reviews
**before anything is queued**; no `P-<agent>` phase is filed without that review.

## What "supported" answers

A catalog row (`ddflow/harnesses/catalog.toml`, 30 rows: 13 `in_agent`, 17 `orchestrator`) asks one
question of a descriptor, and the descriptor answers it in the facts three-valued states
(`ddflow/services/facts`): `verified` (the overlay checked it), `documented` (the descriptor declares
it), `unverified` (left out), `none` (a documented absence), or **not applicable** (a row that names no
descriptor field — a ddflow-side knob). The derivation is total and never guessed (PAR-answers): a row
answered `unverified` is the one thing that does **not** count as supported, so it is exactly the
backfill backlog. A gap is one `(agent, feature)` answered `unverified`; there are **597** across the
25 agents today ("a few hundred rows", as the task filed it).

## The backfill, grouped

The 597 gaps are not 597 independent questions. They collapse into three groups, because the same
catalog row is asked of every agent and answered from the same descriptor v2 sections:

| Group | Catalog rows | Unverified per agent | Answered from |
|---|---|---|---|
| shared **orchestrator** backlog | the 17 `[orchestrator]` rows | 14–16 | `[headless]`, `[autonomy]`, `[caps]`, `[meters]`, `[capabilities]`, `[orchestration]`, `[continuation]` |
| shared **in-agent** backlog | the 13 `[in_agent]` rows | 6–9 | `[instructions]`, `[mcp]`, `[hooks]`, `[skills]`, `[commands]`, `[subagents]`, `[detect]` |
| already-answered rows | a handful per agent | 0 | verified by the shipped descriptor (e.g. `lean-tool-profile`, `approvals-relay`, `key-by-env-name` are ddflow-side knobs — not applicable, never guessed) |

The 13 `in_agent` features (tool direction): `instruction-file`, `mcp-config`, `lean-tool-profile`,
`session-start-brief`, `pre-tool-enforcement`, `post-tool-recording`, `stop-gate-reminder`,
`skills-and-commands`, `agent-session-identity`, `approvals-relay`, `session-ingest`, `trust-handling`,
`version-detection`.

The 17 `orchestrator` features (lane direction): `headless-launch`, `state-dir-isolation`,
`key-by-env-name`, `permission-mode`, `budget-limits`, `stream-mapping`, `usage-and-cost`,
`limit-detection`, `stop-on-lease-revocation`, `steer`, `resume`, `hook-injection-in-lanes`,
`conformance-levels-1-7`, `model-visibility`, `cost-exposed`, `subagent-model-control`, `patterns`.

Per-agent unverified counts (in-agent / orchestrator / total), from `gap_tasks.rows()`:

| Agent | in_agent | orchestrator | total |
|---|---|---|---|
| claude | 8 | 15 | 23 |
| kilo | 8 | 15 | 23 |
| opencode | 8 | 15 | 23 |
| goose | 8 | 15 | 23 |
| gemini | 9 | 16 | 25 |
| codex | 9 | 16 | 25 |
| copilot | 9 | 16 | 25 |
| vscode | 9 | 16 | 25 |
| cursor | 9 | 16 | 25 |
| kimi | 9 | 16 | 25 |
| glm | 9 | 16 | 25 |
| qwen | 9 | 16 | 25 |
| antigravity | 9 | 16 | 25 |
| devin | 9 | 16 | 25 |
| qodo | 9 | 16 | 25 |
| tabnine | 9 | 16 | 25 |
| dsh | 9 | 16 | 25 |
| cline | 8 | 16 | 24 |
| windsurf | 8 | 16 | 24 |
| replit | 8 | 16 | 24 |
| openhands | 8 | 16 | 24 |
| cody | 8 | 16 | 24 |
| grok | 5 | 15 | 20 |
| vibe | 6 | 14 | 20 |
| aider | 6 | 14 | 20 |

The two already-answered tails — `grok` (5/15) and `vibe`/`aider` (6/14) — are the agents whose
descriptor has already answered a few rows (`grok` a hook/tool surface, `vibe` its descriptor landed,
`aider` its tool surface); the rest share the same two-group shape. So the backfill is: file one
`P-<agent>` phase per agent, each carrying its 20–25 gap tasks dependency-ordered, deduped by
`(agent, feature)` so rerunning is harmless.

## Existing answers, not duplicated

- **`vibe`** — its descriptor already landed as `VB-descriptor`; the surviving unverified rows are
  filed under `P-vibe`, never re-answered from scratch.
- **`zcode`** — support is suspended (`zcode_support_suspended`); the `ZC-*` tasks (`ZC-descriptor`,
  `ZC-probe`) are the existing answers for zcode. No `P-zcode` phase is filed, and no zcode row is
  duplicated.

## Order in the queue

Filing per `P-<agent>` follows `DESCRIPTOR_FIRST` (`descriptor`, `probe`, `hooks`, `mcp`, `skills`,
`driver`, `parity`): each task's `needs` runs descriptor-first, so a descriptor is answered before the
probe that reads it, before the surface rows that cite it. Waves are stamped as the queue does.

## Done when

This file exists and names the grouped backfill for operator review (it does). After the operator
reviews, the wave driver files one `P-<agent>` phase per agent from `gap_tasks.rows()` — a follow-up,
not part of this task — and `PAR-new-agent-flow` gives a new agent its `P-<agent>` phase in the same
step it is scaffolded.
