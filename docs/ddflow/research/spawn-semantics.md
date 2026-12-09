# How delegation behaves, per harness (P-spawn.facts)

Read 2026-11-16 by lane-spawn-facts; opencode's V2 contract and 2.3.0 operator observation were
reconciled on 2026-11-29 for B-control-session-foreground. The values live in each descriptor
(`ddflow/harnesses/<id>.toml`): a flat `[spawn]` section (`native.*` for the harness's own
subagent call, `process.*` for an independent session) with provenance in
`[facts."spawn.<key>"]`. `ddflow harness facts --agent <id>` lists them. The typed, strictly
loaded section is P-spawn.descriptor; it takes these values over.

Keys: `native.tool`, `blocking` (does the call stop the parent's turn by default), `background`
(can it run without stopping the parent), `steer`, `resume`, `abort` (all yes, no or unknown),
`background_arg` (the harness-defined argument name that must be true), `result` (how the output
returns), `depth`, `isolation`. `unknown` is always status `unverified`:
nothing is guessed. `verified` means read from a binary or observed (the fact carries its probe and
tool version); `documented` means read from the vendor page named in `src`; a value from an agent
report only is `unverified`.

The spawn planner treats these as safety facts, not labels. A native route is usable for long work
only when `native.blocking = no` and `native.background = yes` are verified or documented and the
call carries an effective true background argument not listed as unverified. Its name comes from
`native.background_arg` in the descriptor (overridable through the existing spawn fact-overrides
route), never a provider-specific allowlist in planner code. Blocking, unknown and
unverified leads fall through to a detached supervised/headless process, then to an explicit manual
brief if no process exists. `spawn.route_order` therefore orders only safe routes; it never makes a
blocking route eligible, and Ctrl+B/manual detachment is never part of the plan.

## What was probed, and what was not

Only `--help` and `--version` were run (free, no network, no credential, no model). Probe: `claude
--help` and `claude agents --help` (Claude Code 2.1.323), `kilo --help`, `kilo run --help`,
`kilo serve --help` (Kilo 7.8.27). No real agent, no `kilo serve`, no session was started: a
model-backed observation costs money and a server may reach the network, so each such probe
needs the operator's consent (and, for Grok, Cursor, Gemini, Antigravity, Copilot and Codex, the
operator's credentials: `needs-operator-credentials`). Opencode is not installed here; its verified
values are the earlier observations R-spawn-opencode-probe and R-opencode-blocking-observed
(opencode 1.19.0). Vendor pages were read with a fetch tool; a page that is silent on a point
leaves it `unknown`.

## Claims and findings

FALSIFIER of the item: a harness has no way to run work outside the master's turn, or a recorded value is
believed without a source. Neither holds: every target has a background route, and
`tests/test_spawn_facts.py` refuses an `unknown` that is not `unverified` and a `verified` without
a probe and version.

- Claim 1 (Kilo task blocks the parent; a server session plus prompt_async does not): `unverified`
  lead. Operator-observed on Kilo; opencode 1.19.0 (same engine family) was observed blocking. The
  CLI half is verified from help: `kilo run -s/--session`, `--fork`, `--attach <url>`, `kilo serve`,
  `kilo attach`. The prompt_async and abort routes were read on opencode 1.19.0's schema, not on
  Kilo 7.8.27. To verify: `kilo serve` plus a model-backed child (consent).
- Claim 2 (Claude run_in_background returns at once, notifies, SendMessage continues):
  `documented` for the notification and SendMessage. NEW: the sub-agents page says that with
  nothing configured a subagent starts in the background in interactive sessions (fork mode), and a
  foreground one blocks; so `native.blocking` is `no`, not "yes unless run_in_background". The
  `-p` default is not read. `claude --bg` (returns at once, prints an id; `claude agents`,
  `attach`, `logs`, `stop`, `rm`; `--resume <id>` continues in the background) is `verified` from the
  help text.
- Claim 3 (Codex spawn_agent): the page names no programmatic call. Steering and stopping are by
  asking Codex; results are consolidated into the parent's response. Blocking, resume and depth are
  `unknown`.
- Claim 4 (Gemini subagents): results return to the main agent; subagents cannot call subagents
  (depth 1); blocking, steering, resume and abort are not documented (`unknown`). The page says
  Gemini CLI was replaced by Antigravity CLI on 2026-06-18.
- Claim 5 (Cursor, Antigravity): Cursor documents foreground blocking, `is_background`, resume by
  agent id and depth 2; steer and abort are not covered. Antigravity documents background
  subagents, steer by message, resume, abort and a depth of 10; whether the invoking call waits is
  not said.
- Claim 6 (Copilot cloud delegation): background in a cloud environment, results on a branch;
  whether the local session blocks, and steering, are not documented.
- Claim 7 (Cline): `spawn_agent` blocks (the main agent waits), the final reply returns; nothing
  on background, steer, resume or abort.
- Opencode: 1.19.0 observed blocking, background route returning false, and abort freeing the
  parent. On 2026-11-29 the operator reported that installed opencode 2.3.0 likewise needed Ctrl+B
  for every foreground task. DIFFERENCE: the official V2 agents documentation says subagents always
  run in the background and report when a child goes idle. The documentation describes the intended
  contract but does not reconcile the observed control-session blocking, and no new tool flag was
  found or guessed. The planner therefore keeps `task`/`subtask` ineligible for long work and chooses
  a detached supervised/headless process whose return leaves the control session free.
- Grok: `run_in_background` default true comes from an agent report and is `unverified`; the docs
  page confirms only child sessions and a summary on return.

## claude

Verified from `claude --help` 2.1.323: `--bg`, `agents`, `--resume`, `--fork-session`, `stop`.
Documented: Agent tool, SendMessage, TaskStop, depth 3, worktree isolation.

## kilo

Verified from help: the process route flags. Everything about the task tool is `unverified` or
`unknown`; probe to run with consent: a model-backed parent that calls the task tool, timing the
parent's busy state against the child's.

## opencode

The 1.19.0 binary observation and the operator's 2.3.0 foreground/Ctrl+B observation agree on the
safe planning result; the official V2 documentation difference stays recorded above rather than
being converted into an unverified `background` argument. A separate local headless probe on
2026-11-29 read OpenCode 2.3.0 `run --help`: `--worktree` starts a new session in a new git
worktree, not a directory alias; `--dir` was rejected with exit 1. The shipped headless descriptor
therefore relies on the lane's existing process cwd and still uses `--model`, `--format json`,
`--file` and `--auto`. A legacy `dir_flag` is ignored for a detected V2-or-newer binary but remains
supported for OpenCode V1 and Kilo, covering an in-place binary/configuration upgrade.

## codex

Documented steer, abort, result, sandbox inheritance. `spawn_agent` is an agent report.

## gemini

Documented result and depth 1; the rest `unknown`. Probe needs the operator's Gemini credentials.

## cursor

Documented blocking, background, resume, result, depth 2, isolation. Probe needs credentials.

## antigravity

Documented background, steer, resume, abort, depth 10, App workspace isolation. Probe needs credentials.

## copilot

Documented background, result, cloud isolation. Probe needs credentials.

## cline

Documented blocking, result, isolation. Probe: the `cline` CLI with a model credential.

## grok

Documented result only; background default, resume_from, depth and worktree isolation are
`unverified` agent-report values. Probe needs credentials.
