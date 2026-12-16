# Adding an agent (a harness)

An agent is **data**: one descriptor file, `ddflow/harnesses/<id>.toml`. No Python changes
for an agent whose hooks fit an existing style. The README's table of supported agents
(`README/agents`) is rendered from the descriptors, so a new file adds its row.

You finish with four things. `tests/test_harness_conformance.py` checks the descriptor, the
fixtures and the hooks with no new test, and `tests/test_harness_registry.py` checks that the
delta file exists:

1. a descriptor, with every fact either stated, or marked absent, or left out (not verified);
2. payload fixtures for each hook event the agent sends;
3. a delta note: the file the descriptor's `delta` names (it already ends in `.md`), under `ddflow/templates/drivers/deltas/`;
4. one passing conformance run for the new id.

## The three-valued rule

For every fact the descriptor says one of:

- a **value** (`path = ".gemini/settings.json"`);
- **documented absent** (`none = true`, `style = "none"`, `shape = "none"` with `path = ""`);
- **nothing**, which means *not verified*. ddflow never guesses: it reports the step
  `unknown`, and `ddflow harness show <id>` lists it under `not verified`. (`harness doctor` reports drift, not missing facts: a clean doctor is not evidence that anything was verified.) Writing `none` for something you did not
  check is the one wrong answer.

Per-fact provenance goes in an optional `[facts."section.key"]` overlay with the shared
record's fields: `s` (verified, documented, unverified, none), `src`, `d` (ISO date), and
optional `ver` (tool version) and `note`. A value with no overlay reads as `unverified`.
`ddflow harness facts [--agent X] [--unverified]` renders the table. Control planes and ACP
adapters have no descriptor: their rows come from `ddflow/templates/control_plane_facts.toml` and join
the same table, `--agent paseo` included. A project overrides a fact, or records one it probed
itself, in `.ddflow/control_plane_facts.toml` (see `docs/ddflow/research/control-planes.md`).

Cite where each value came from in `[verified]`: `sources` (at least one URL), `date`, and
`unverified = [...]` for the facts you could not check. A key the loader does not know is an
error that names the key and the file.

## Worked example: a made-up agent `acmecli`

This block is parsed by `tests/test_adding_a_harness.py`, so it cannot rot.

```toml acmecli.toml
id = "acmecli"
rank = 40
family = "acme-cli"
title = "Acme CLI"
delta = "acmecli.md"

[mcp]
path = ".acme/mcp.json"
shape = "mcpServers"

[instructions]
reads = ["ACME.md", "AGENTS.md"]
agents_md = "yes"
claude_md = "no"

[hooks]
style = "claude"
file = ".acme/settings.json"
emitter = "plain"
block = "exit2"
session_id = "session_id"
inject = ["session_start", "prompt"]

[hooks.events]
session_start = "SessionStart"
prompt = "UserPromptSubmit"
stop = "Stop"

[plugin]
none = true

[commands]
none = true

[skills]
none = true

[subagents]
none = true

[worktrees]
none = true

[verified]
date = "2026-10-19"
sources = ["https://example.com/acme-cli/docs/hooks"]
unverified = ["bash-tool session id env"]
```

What each section is for:

| Section | Says | Read by |
|---|---|---|
| top level | `id` (must equal the file name), `rank` (order of detection and of the README table), `family` (the model-family label used by review independence), `delta`, optional `title` | everywhere |
| `[mcp]` | the file that registers MCP servers and its `shape` (a project file; for `none` no file exists): `mcpServers`, `servers`, `mcp.servers`, `opencode`, `copilot`, `toml.mcp_servers`, `cordis-patch-yaml`, `none`; `cordis-patch-yaml` is a launch-time overlay file ddflow owns (dsh reads MCP only from patch layers, never a project file), written as marker-tagged rows; `approve_file`, `approve_key`, `deny_key` when the agent needs a server approved before it starts it; optional `config_file`, `config_format`, `config_key`, `home_env` (all four together) and `config_settings` when the agent has no MCP launch flag and reads its servers from a config file in its own home: a launched lane gets a private home holding ddflow's one entry and the variable points the agent at it (YAML, TOML or JSON). `home_vars`: variables that move its files off HOME; a lane drops them from `pass_env` unless `share_home_vars` | `adopt`, `onboard harness` |
| `[instructions]` | which files the agent reads and whether it reads `AGENTS.md` (`yes`, `no`, `conditional`, `config`, `fallback`, `nv`) | `adopt`, AGENTS.md |
| `[hooks]` | the hook `style` (`claude`, `gemini`, `copilot`, `cursor`, `cline`, `cascade`, `antigravity`, `plugin`, `toml_hooks`, `none`), where it lives, how a payload is normalized and an answer emitted, how a refusal is signalled (`block`), and which events can inject text (`inject`) | `hooks install`, `hooks run` |
| `[hooks.events]` | canonical event to the agent's event name: `session_start`, `prompt`, `pre_tool`, `post_tool`, `pre_compact`, `stop`, `session_end` | hook writers, the ladder |
| `[plugin]` `[commands]` `[skills]` `[subagents]` `[worktrees]` | the other surfaces the agent has, or `none = true` | `adopt`, `inventory` |
| `[detect]` `[headless]` (lane launch: `base_url_flag` carries the route's endpoint, `max_turns_default` is the cap a lane always gets) `[continuation]` `[meters]` `[caps]` `[autonomy]` `[telemetry]` | descriptor v2, agent parity: how the agent is recognised (`client_names`, `env`, `process_names`); how it runs unattended (the launch `argv`, `model_flag`, `effort_flag`, `mcp_flag`, `max_turns_flag`, `output_flag`, `output_format`, `resume_flag`, `dir_flag` (carries the lane worktree), `file_flag` (hands over the task file, always last; without it the task goes on stdin), `key_env` (the variables the agent reads its API key from; a route lane hands the key under these names only, by name), `base_url_env` (the variable that carries the route's endpoint), `lane_env` (fixed non-secret values a route lane sets), `prompt_flag` (the flag a one-shot spawn plan gives the task text after, such as copilot's `-p`; without it the text is a positional word), `standalone_flag` with `standalone_since` (the flag that gives a run a private server which ends with the run, for an agent that otherwise uses a shared background service, and the first version that has it; a lane passes it only to a binary whose read version has it), `lane_end_argv` with `lane_end_since`, `lane_end_when`, `lane_end_pid_key` and `lane_end_timeout_s` (the agent's own command that ends what a lane left running, run under the lane's HOME at cleanup, only from that version on and only when that path under the lane home exists; with a pid key, that file is JSON and the command runs only when the pid under that key is a live process whose HOME or working directory is inside the lane home; default 30 s; what could not be ended is reported in the lane's final detail), `exit_codes`, and `autonomy` naming a profile of `[autonomy].profiles`; the permission flags themselves live in `[autonomy]`, never in `[headless]`); how it keeps going (`mechanism` = `stop-hook-block`, `followup-message`, `plugin-idle-prompt`, `plugin-agent-end`, `external-driver` or `none`, with `cap`, `goal_command`, `loop_guard`, and `background_field`, the stop payload key that reports the still-running background subagents as a count, list or map, so ddflow waits instead of re-prompting; omit it when the harness reports none and the stop is unaffected); `context` and `quota` sources; `mcp_tools`, `instructions_bytes`, `subagent_depth`; unattended permission `profiles` and `files`; `transcript_path`, `transcript_format`, `otel`. Each is absent (not verified) or `none = true` | headless driver, governor, lanes |
| `[spawn]` | how delegation behaves, flat dotted keys, strictly loaded (an unknown key or an invalid value is refused, naming it). Native route: `native.tool`, `native.blocking`, `native.background`, `native.steer`, `native.resume`, `native.abort` (each `yes`, `no` or `unknown`), `native.result`, `native.depth` (a whole number), `native.isolation`, `native.model_param`, `native.effort_param`. Process route: `process.launch` (`headless` = the `[headless]` argv), `process.session`, `process.continue_flag`, `process.steer`, `process.abort`, `process.server`. Manual route: `manual.open`. A key left out is NOT VERIFIED; `unknown` says someone looked and could not tell; `no` or `none` is a documented absence; `none = true` is the whole section documented absent. Each key's provenance is `[facts."spawn.<key>"]` | `ddflow spawn --plan` |
| `[research]` `[plan]` `[bot]` `[adapters]` `[doors]` `[acp]` `[platform]` `[governor]` `[test]` | names reserved so one task owns each; today `none = true` or string values; the owning task only fills values under its name, it adds no section | their owner tasks |
| `[env]` | the environment variables that carry the agent's session id (`session_id = [...]`) and, when it has them, its process id (`pid = [...]`) and the directory of one file per live session (`sessions_dir`, files `<pid>.json` with `sessionId` and `procStart`) | session identity, attribution, lane owners |
| `[verified]` | sources, date, probe, record | `harness show`, review |

Managed-lane continuation is scoped (B15de17e5f4): a ddflow-launched agent (its `lane.launched` note) is never offered another item at a stop. A recorded blocker (`item.paused`, `item.blocked`, `lane.parked`) produces one final stop-and-report, then nothing; an ended item stops without a final message. User-run sessions keep plain behaviour; all continuation mechanisms share `core.continuation`.

Holder-less blockers latch for every writer (B-continuation-latch-authorship-unchecked): they are queue state, not authorization; hiding one would let the lane continue blocked work indefinitely. Other holders are ignored unless the lane wrote the event. The final report hands resumption to the launching controller, and an unblock/resume re-arms the latch; no controller stamp is needed.

A hook style with no writer yet (`plugin`, `cascade`, `cline`, `antigravity` today) is
loaded and reported: `onboard harness` says `unknown` for its hooks step, never `n/a` and
never `done`. A new style is a small writer in `ddflow/services/hookwriters/`, not a new
descriptor field.

The ladder: ddflow installs the best level the agent supports, in this order: `native hook`,
`plugin`, `first-call` (the first MCP call carries the brief), `mcp-text` (the MCP handshake
instructions), `instruction text`, `none`. `ddflow harness show acmecli` prints the level per
event.

## Fixtures

For every event the agent sends to a command hook, record the real stdin once and save it as
`tests/fixtures/harness/acmecli/<event>.json`:

```json
{
  "_meta": {"recorded": true, "source": "acme 1.4.2 --debug-hooks", "version": "1.4.2"},
  "stdin": {"session_id": "s-1", "prompt": "hello"},
  "expect": {"session_id": "s-1", "prompt": "hello"}
}
```

`expect` is what the normalizer must produce. A fixture written from the documentation
instead of a recording says `"recorded": false` and `"version": "unversioned"`; the
conformance run accepts it and the table of gaps keeps it visible. An agent with a command
hook and no fixtures is reported as a skipped test, a visible gap.

### Recording them

`ddflow harness record` takes the recording. It never starts the agent or calls a model: the
session is yours, and so is what it costs.

```sh
ddflow harness record acmecli --prepare /tmp/acme-rec    # a new scratch project, adopted, with taps
cd /tmp/acme-rec && acme                                 # one prompt, one tool call, one ddflow_brief
V="$(acme --version)"
ddflow harness record acmecli --from /tmp/acme-rec --agent-version "$V"          # report only
ddflow harness record acmecli --from /tmp/acme-rec --agent-version "$V" --write
```

`--prepare` writes a capture hook for every event the descriptor maps (adopt alone installs only a
few) and stands a tap in front of the MCP server. `--from` keeps the first payload of each event
and writes `<event>.json`, plus `session/mcp.json` (request and reply pairs) and
`session/adopt.json` (what adopt wrote). A reply over `[hooks].fixture_max_reply_bytes` is replaced,
after redaction, by `_truncated` with its size; a long string ends in `[cut N chars]`. Each file carries the date and the
`--agent-version` you give; without one the answer is `unavailable` and nothing is written.

Paths, session ids and UUIDs are replaced and the rest goes through the `log` redaction profile.
A leak that survives refuses the whole write. Read the result before committing it anyway: a
prompt or a tool's output is kept as it was said. A re-recording replaces the fixture; git
holds the older one. An agent whose hook style has no writer gets its MCP traffic tapped only,
and `--prepare` says so.

`ddflow harness record <id>` alone lists what is recorded and flags a recording older than
`[hooks].fixture_max_age_months`, or of another major version with `--agent-version`. A tier-2
agent's line also gives its checklist's `Date walked`, flagged by the same age.

## The delta note

Copy the shape of an existing delta (for example `deltas/gemini-cli.md`): the driver is
canonical, and the delta lists only what differs: how iteration continues, how to ask the
operator, how to spawn a subagent, where the rules live, file-reference syntax. Name it as the
descriptor's `delta` says. Do not copy the driver; a copy drifts.

## The conformance run

```
uv run pytest tests/test_harness_conformance.py tests/test_harness_registry.py -k acmecli -q
```

It checks for the new id: paths are project-relative; every mapped event is canonical and the
ladder is total; the normalizer and emitter named exist; each fixture normalizes to its
`expect`; installing hooks twice changes nothing and uninstalling restores the operator's
file; `adopt` twice changes nothing. A live probe (`<id> --version`) runs only when the binary
is on `PATH`; otherwise it is **skipped, a recorded gap, never a pass**.

Then `ddflow pins regenerate` to add the README row, and `ddflow harness show acmecli` for the not-verified list and `ddflow harness doctor acmecli` for drift.

## Tiers: how much testing an agent gets

From D-agent-compat. Put the agent in the lowest tier you can honestly support.

| Tier | Agents | Test |
|---|---|---|
| 1 live headless smoke | agents with a headless mode, an MCP client and hooks (Claude Code, Codex CLI, Gemini CLI, Copilot CLI, Kilo, opencode, Qwen Code, ...) | a real run with a 3 USD cap, majority of 3, weekly and before a release |
| 2 fixtures only | IDE agents with no headless mode (Cursor IDE, Cline, Antigravity, Aider, ...) | recorded payload fixtures, the conformance run, and a person walking `docs/ddflow/agents/checklist/<agent>.md` |
| 3 advisory cloud bots | cloud agents that open pull requests | a sandbox repository, when the operator creates one |
| 4 event sources only | Dependabot, Renovate, CodeRabbit, Qodo | none; their events are read |

Credentials come from the environment or the git-ignored local config, never from a commit. A
missing key, CLI or rate limit is `unavailable`, never a pass. A tier-1 agent also needs a headless command for the smoke harness (B-ac-smoke): `[headless]`
`argv`, `max_turns_flag` and an `autonomy` profile are enough. A reserved `[test]` section
overrides or adds to it; every value is a string:

```toml
[test]
detect = "acmecli --version"   # run to prove the CLI works (exit 0)
argv = "acmecli run"            # replaces [headless].argv
env_keys = "ACME_API_KEY"       # comma list; an unset key makes the run unavailable
turn_flag = "--max-turns"       # the turn cap flag
exit_codes = "0"                # comma list of accepted exit codes
```

### Headless, detect, autonomy and acp facts: the evidence rule

A `[headless]`, `[detect]`, `[autonomy]` or `[acp]` value is data; its provenance is a
`[facts."<section>.<key>"]` overlay with `s`, `src`, `d` and, for a probed fact, `ver`
(the tool version it was read on) and `probe` (the read-only command that re-reads it).
`verified` means it was read on a machine that has the tool, by a read-only probe only
(`--version`, `--help`, a subcommand's help, listing config): no model call, no login, no
network, no session. `documented` is a value read from a vendor page or an earlier recorded
probe that was not repeated. Whatever needs a model run stays `unverified` and goes in
`[verified].unverified` as `probe: <the exact command a person would run>`, with the cost
stated; a flag that a tool's `--help` does not list is left out, never guessed. A section the
agent has no native form of says `none = true` (claude has no ACP server: `[acp] none = true`);
kilo fills `[acp]` with `command` and `cwd_flag`. `kilo` and `opencode` share one run command:
the lane (`ddflow/services/lanes/opencode.py`, `argv_for`) reads its run command, model and
output flags and `--auto` profile from the descriptor; only `--dir` and `--file` stay in code.
`ddflow harness test <id>` grades `headless` by counting its facts read against unverified.
The shipped claude and kilo facts were read on claude 2.1.323 and kilo 7.8.27 (2026-11-14).

`scripts/ci/agent-smoke plan` lists the commands and runs nothing; `agent-smoke run <agent>
--live` starts the REAL agent in a throwaway project (`agent.smoke` records the verdict). It
asserts only on the event log: the MCP tool was called, a claim exists under a distinct
identity, the item completed or was released, no stray lease, the event shard committed. A
missing session.started or session.prompt (a harness at the "no native prompt hook, first-call
fallback" level is expected to lack the latter) is listed as a gap in the report, not a failure.
The smoke never installs an agent CLI on its own: a missing one is `unavailable`. Only with the
operator's consent (`run --consent-install '<command>'`, run with `$AGENT_SMOKE_PREFIX` set to a
scratch directory, never a global location) is it installed first, per D-agent-compat. Exit codes: 0 pass, 1 fail, 2 unavailable, 3 refused.

## Overriding a value

Every value is data a project may override in its config; the descriptor is the default, not
the only source. The upgrade manifest records a changed descriptor, so a project learns its
agent's facts moved. A `[spawn]` value can be replaced per key by an override entry
(`harness.route.key=value`, for example `kilo.native.blocking=no`): the loader takes the entries
as a parameter (`ddflow.services.spawn.facts.load(harness, overrides)`), refuses a malformed or
invalid one naming it, and marks an overridden native tool `unverified`. The config knob that
feeds it (`[spawn].fact_overrides`, settable in the file, with `ddflow config`, or over MCP) is
the follow-up task P-spawn.descriptor-config; until it lands no config key reaches the parameter.

## Does the agent honour `list_changed`?

Whether an agent re-fetches its tool list when the server says it changed decides whether an upgrade
can be applied without restarting it. That fact is not in the descriptor: it lives in the client
table, `ddflow/mcpshim/clients.py`, which the stdlib-only shim also reads. Add a row there with
`harness = "<id>"` (and the `clientInfo.name` the agent sends, with its evidence); `ddflow harness
show <id>` then prints it. An agent with no row is shown as `no client row` and treated as unknown,
which is hard. `scripts/ci/mcp-client-probe row <id>` finds out for an agent whose CLI is installed.

## Checklist

`ddflow harness add <id>` scaffolds the descriptor and, in the same step, prints the
**generated parity tasks**: the `P-<id>` phase — one task per catalog row the skeleton left
unverified, ordered descriptor-first (in-agent features, then orchestrator, deduped) — the
checklist below, filed as tasks instead of ticked by hand. Answering those tasks (the
descriptor-first order: `descriptor`, `probe`, `hooks`, `mcp`, `skills`, `driver`, `parity`)
is what fills the descriptor in:

- [ ] `ddflow/harnesses/<id>.toml`, id equal to the file name, `[verified]` filled
- [ ] `tests/fixtures/harness/<id>/<event>.json` for each hooked event
- [ ] `ddflow/templates/drivers/deltas/<delta>`
- [ ] `uv run pytest tests/test_harness_conformance.py tests/test_harness_registry.py -k <id>` green
- [ ] `ddflow pins regenerate`; `ddflow harness show <id>` lists no fact you could have checked; `ddflow harness doctor <id>` shows nothing broken

Once a harness has a private provider block, `ddflow model resolve --harness <id> --route <route> [--model <model>]` shows what it would mean with a given route and model (without `--model`, the route's default served model), with the source and date of each fact (docs/ddflow/model-resolve.md).
