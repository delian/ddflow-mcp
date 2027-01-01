# Lane driver contract

Code: `ddflow/services/lane_driver.py` (contract and registry), `lane_headless.py` (the
`process-headless` transport). Decision D-DRV-4; research `research/driver-architecture.md` 4.4.

## The contract (small and stable)

```
Lane.capabilities: frozenset[str]            # most the transport can do
Lane.start(spec: LaunchSpec) -> LaneHandle | Result     # Result = unavailable | failed
Lane.events(h, idle_s=None) -> Iterator[LaneEvent]      # canonical, bounded, redacted
Lane.steer(h, text) -> Result                # unavailable unless "steer" in h.capabilities
Lane.stop(h, grace_s=None) -> Result         # TERM, wait, group KILL, remove private files
Lane.status(h) -> LaneStatus
```

Capabilities: `steer interrupt resume usage tool_events permission_broker`. A handle carries its
own set (a lane with no stream rules claims no `usage`). A missing capability returns
`Result("unavailable", why)`; no driver imitates one. `Result.status` is `ok | unavailable | failed`.

`LaneEvent(seq, lane, event, fields)`; `event` is one of `started tool usage settled limit error`
(E5). `LaneStatus` states: `starting running exited failed stopped`, plus pid, exit code and its
meaning (descriptor `exit_codes`), a detected usage limit (E6) with its reset text, the agent's
session id, and counters `events skipped dropped`.

## Building a spec

`spec_from_headless(name, headless, autonomy=..., model=, effort=, max_turns=, mcp_config=,
session=, cwd=, env=, fixed_env=, home_env=, pass_env=, stream_rules=, limit=, scope=, ...)`
turns a descriptor's `[headless]` into a `LaunchSpec`: the argv template plus each named flag
with its whole-element placeholder (E4), the `[autonomy]` profile flags, and the output flag. A
descriptor gap (no template, no flag for a value asked, missing autonomy profile) is `unavailable`.

## Rules every transport keeps

- argv list, never a shell; executable never a placeholder (E4 refuses a shell).
- Keys by env NAME: `env = {child: SOURCE_NAME}`; values are read at launch, kept out of reprs,
  statuses and error text, and replaced by `[redacted]` in event fields. A key variable that is
  not set refuses the launch.
- Lane-private home: `HOME` (and `home_env`, e.g. `CODEX_HOME`, `DSH_HOME`) point at a 0700
  directory; only `[lanes].pass_env` names and the spec's own env reach the child. Telemetry-off
  literals (D-dsh-telemetry) go in `fixed_env`. A temporary home and any prompt file are removed by `stop` (call it after the lane ended too); a caller's
  is not.
- Git identity: the private home hides the launcher's git config, so a lane whose `cwd` is a work
  tree gets `user.name` and `user.email` as git resolves them there, passed as `GIT_AUTHOR_*` and
  `GIT_COMMITTER_*` values, never the config file. A variable the spec already sets stays. With no
  identity the launch refuses, naming what is missing; there is no placeholder, and git's own
  `EMAIL` fallback does not count even if `pass_env` carries it. A lane with no `cwd`, or outside
  any work tree, gets none.
- Cleanup is one process-group kill (`infra.proc.kill_group`), optionally inside a systemd scope
  (`[lanes].scope = systemd`; unavailable, never silently dropped, where systemd-run is missing).
- Bounded: stream lines over the engine limit are skipped; unread events drop oldest and count
  (`[lanes].event_buffer`).

Knobs: `[lanes].stop_grace_s`, `event_buffer`, `scope`, `pass_env`, `stream_rules_dir`.

## Adding a transport

Implement the five calls plus `capabilities`, then `register_transport("acp", factory)` at import
and list the module in `BUILTIN_TRANSPORTS` if it ships in the tree. Planned: `acp`
(AC-backend), `rpc-jsonl` (Pi), `http-server` (OpenCode, Kimi web), `tmux`
(CP-backend-iface); `launcher` (P-agent-parity.launcher) calls `driver_for(transport)`.
`process-headless` has no `steer`: the prompt is its argv; a resumed session is a new `start`.
Test a driver with a fake agent replaying recorded stdout and exit codes
(`tests/fixtures/lane_driver/fake_agent.py`).

## Runtime budget stop

Admission (`launch`) is the estimate; the runtime half stops a runaway lane. When
`[swarm].budget_stop_enabled` is on (default true), the lane supervisor sums a running lane's
`usage` events (`part.cost`) and interrupts it once at the template's `budget_usd` — the cap a
prompt such as "stop lane X at 2 USD" sets in the lane template — with a soft warn at
`budget_warn_fraction` and a grace of `budget_stop_grace_s`; a lane whose usage cannot be read
is reported cap-unenforced, never silently uncapped. Logic: `ddflow/services/lanes/budgetstop.py`
(`enforce`), the one reader of a live lane's events beside `swarm/conformance.py`; it calls the
adapter's `interrupt` capability (or the contract's `stop` where a transport has no `interrupt`),
so the lane is stopped, not launched or watched by ddflow itself (D-sched-no-daemon).

## Model endpoints (SW-local-endpoint)

`ddflow/services/lanes/endpoint.py`. A route is catalog data (`models/routes.toml` plus the
git-ignored `.ddflow/local/models.toml`; template `models/routes/local.example.toml`): the
`endpoint` fact (base URL, key env NAME, served model) and the facts `window max_output
tool_call streaming concurrency`. `resolve(cat, route)` gives an `Endpoint` or an `unavailable`
Result; an unproven `tool_call` refuses (unqualified, not piloted). `write_private(ep, harness,
home)` renders `templates/harness/opencode/provider.json.j2` to `<home>/.config/kilo/kilo.json`
(or opencode's) at 0600; pass that `home` as `LaunchSpec.home` and `launch_env(ep)` as
`LaunchSpec.env`, `model_arg(ep)` as the model. Kilo refuses `{env:NAME}` in project config, so
the block lives only in the lane home. Facts about each harness: `models/routes/harness-provider.toml`
(kilo 7.8.18 and opencode 1.19.0 verified offline with `debug config`; live tool-call probe unavailable until the
operator consents). A harness row may carry `settings`, a table of top-level config keys every lane's
private file gets (shipped for the whole opencode family: `share = "disabled"`, because a lane's HOME is
private and the person's own `share` setting is not read there); a row may not set a key the block
writes itself. `ep.concurrency` is the cap the scheduler applies to lanes on that endpoint.

## Any harness with a `[headless]` descriptor (XA-lane-generic-prepare)

`lanes.launch` starts any harness whose descriptor (shipped, or a project override in
`.ddflow/harnesses.d/<id>.toml`) carries a `[headless]` launch template: a descriptor with
`[headless]` is launchable once it also names an `autonomy` profile and a way to hand over the MCP
entry (`mcp_flag`). `ddflow/services/lanes/prepare.py` decides how: `resolve(harness)`
returns a registered extension (opencode and kilo keep their provider block and hook plugin) or
the generic one, or an `unavailable` Result that names the file and key to add. The generic
`prepare()` builds the lane from the descriptor and nothing else:

- **argv, model, effort, max turns, resume:** `spec_from_headless` renders `[headless].argv` plus
  each flag the descriptor names. A value asked for with no flag is a refusal ("no flag for
  model"), never a guess. The template may set `effort` and `max_turns`. An agent with no
  effort flag whose model id takes it names `effort_suffix` instead (opencode `#`): the effort is
  appended to the model (`provider/model#high`), in a spec and in `spawn --plan`, and refused
  when no model is named or the model already carries the suffix.
- **permission mapping:** `[headless].autonomy` names a profile of `[autonomy].profiles`; its flags
  are appended. A template may name another profile (`autonomy = "readonly"`); an unknown one, or
  a descriptor with no autonomy profile (an unattended lane would stall at its first permission
  prompt), refuses.
- **MCP entry:** the ddflow server (spawned in the lane's worktree, with the lane's `DDFLOW_AGENT`)
  is written in the descriptor's `[mcp].shape` (a JSON shape) to `<home>/ddflow-lane/mcp.json`
  (0600) and handed over by `[headless].mcp_flag` (or a `{mcp_config}` argv element). No flag and no
  home config (below), no launch: the lane could not reach the queue.
- **MCP through a config file in the agent's home** (HR-lane-mcp-inject): an agent with no MCP
  launch flag that reads its servers from a config file in its own home (Hermes: `config.yaml`,
  key `mcp_servers`, moved by `HERMES_HOME`) is launchable when `[mcp]` carries `config_file`,
  `config_format` (`yaml`, `toml` or `json`), `config_key` (the dotted key of the servers table)
  and `home_env` (the variable that points the agent at its home). `prepare()` writes ddflow's ONE
  entry (the same command and lane identity as above) to `<home>/ddflow-lane/home/<config_file>`
  (file 0600, directory 0700), plus the descriptor's `config_settings` allowlist (dotted key to
  scalar literal: `true`/`false` are booleans, plain digits an integer, anything else text) and
  nothing else: no secret is ever written there (a key reaches the agent through the process
  environment), and the operator's real home and profile are never read or written. The variable
  is exported to the lane only. `cleanup` removes it with the lane's private files. A descriptor
  with both a flag and a home config gets both. YAML is written through the `YamlIo` port
  ([adapters/yamlio.md](adapters/yamlio.md)), TOML through `TomlIo`. The tests use a fake binary
  (`tests/test_lane_mcp_home_config.py`); that a real agent reads the file is a fact its
  descriptor lists as not verified until a probe records it.
- **private HOME and provider:** the lane runs under its own `HOME`; the template's route supplies
  the served model and the key's environment NAME (the value is read live, never written to a
  file). No provider block is written for a generic harness; one that needs it registers an
  extension.
- **route on the command line, a turn cap always, a silent lane stopped** (HR-lane-driver): an agent that
  takes its provider as flags (Hermes: `--provider custom --base-url ... -m ...`) names `[headless]
  base_url_flag`; the lane route's endpoint URL fills it (only then: an agent without the key is not
  handed one). `[headless] max_turns_default` is the cap every lane gets when its template names none
  (needs `max_turns_flag`): an agent whose own default is unlimited must never run a lane uncapped.
  The supervisor also stops a lane SILENT for `[lanes] run_idle_s` seconds (default 900) or running past
  `[lanes] run_wall_s` (default 0, off) and records class `idle_timeout` (the end record's detail says
  which bound): an agent can hide a rate-limit retry inside itself for minutes, so its own stream cannot
  be trusted to end (`services/lanes/watchdog.py`, a pure verdict and one timer loop).
- **the hook plugins do not block the client** (fix-B-hook-plugin-blocks-client): the lane and
  project plugins of opencode and Kilo start the pre-tool check asynchronously (`pluginask.ASK`),
  so parallel calls overlap; each call still waits for its own answer. Past
  `[hooks].plugin_timeout_s` the check is killed outright and the call goes on unchecked. The
  project plugin's session hooks still wait in place, so that none is lost when the client exits.
- **a call that failed but may have run** (fix-Bbca8f4dec9): a descriptor's `[headless]
  ran_anyway_errors` maps a tool error text to a known ddflow bug. opencode names one: its process
  daemon is given 5 s per request, after which the shell tool reports "opencode-pty request timed
  out" while the command still runs (reproduced with a stand-in model; ddflow cannot change the
  limit). The lane's instructions say to check the effect before running such a call again, and
  `ddflow spawn status <lane> --result` counts them from the event stream, without saying whether
  any of them ran.
- **a lane that hangs at startup is restarted, never one that did something** (fix-B-kilo-run-startup-hang,
  `services/lanes/startup.py`): a client with no stream event, no stdout line, no hook call (the
  guard's mark, or an entry in the lane's event log) and no open TCP connection leaving its processes
  within `[lanes] run_start_s` seconds (default 120, 0 off) is stopped and started again, at most
  `run_start_retries` times (default 2). The connection matters: a client can print nothing at all
  while its model request is pending (kilo 7.8.40, tried against a local stand-in), and such a lane
  is left to `run_idle_s`, as is every lane where connections cannot be read (no procfs) or whose
  harness has neither stream rules nor a blocking lane hook. Each hang leaves `.ddflow/local/lanes/<lane>.hang-<n>.txt` (0600):
  the processes with their state and `wchan`, the ports of open connections, and the end of the
  client's own `*.log` files from the lane home, redacted and bounded. After the last try the lane
  ends `failed`, class `startup_hang`, and its item is released. The cause of the kilo hang that
  led to this is not determined.
- **the route reaches the agent under the agent's own names** (fix-B7921b946e6): a route lane hands
  its key, by variable NAME only (read live at launch, never written into a file), under the
  descriptor's `[headless] key_env` (codex `CODEX_API_KEY`, qwen
  `OPENAI_API_KEY`, copilot `COPILOT_PROVIDER_API_KEY`), and under the route's own variable only when
  the agent names none. The endpoint goes through `base_url_flag`, a whole `{base_url}` word in
  `[headless] argv` (filled with the route's endpoint), `[headless] base_url_env`
  (copilot `COPILOT_PROVIDER_BASE_URL`, qwen `OPENAI_BASE_URL`) or
  a `{base_url}` setting in `[mcp].config_route`, written into the lane's home config with
  `{key_env}` (the key variable's NAME): codex gets a custom provider there, since it ignores
  `OPENAI_BASE_URL`. A keyless route (`api_key_env = ""`) hands no key over, so the settings naming
  `{key_env}` are left out (not run against a real codex without a key). `[headless] lane_env` sets fixed non-secret values (copilot
  `COPILOT_PROVIDER_TYPE = openai`). A route endpoint none of these can carry REFUSES the lane,
  naming the route (never its address) and the key to add; it is never dropped.
  NOT checked yet (bug Bfin1-route-wire-protocol): that the endpoint speaks the agent's protocol (a
  ddflow route is OpenAI-compatible; claude needs an Anthropic endpoint, such as
  a gateway). Such a lane starts and fails in the agent.
- **worktree and task file as flags** (XA-headless-dir-file-fields): `[headless] dir_flag` (kilo and
  opencode: `--dir`) carries the lane worktree `{dir}`, added only when the descriptor names it (the
  process cwd is the worktree anyway); `[headless] file_flag` (`--file`) hands over the private task
  file `{prompt_file}` as the LAST flag (both agents read it as a list). An agent without `file_flag`
  gets the task on stdin. The kilo/opencode extension reads both from the descriptor and refuses a
  descriptor without `file_flag`.
- **the agent's own background service** (fix-B2da8e409cc): `[headless] standalone_flag` with
  `standalone_since` is the flag that gives a run a private server which ends with the run, for
  an agent that otherwise uses a shared background service (opencode 2.x `--standalone`), and
  the first version that has it; a lane passes it only to a binary whose read version has it,
  and says so when the version could not be read. `[headless] lane_end_argv` with
  `lane_end_since`, `lane_end_when`, `lane_end_pid_key` and `lane_end_timeout_s` (required with it) is
  the agent's own command that ends what a lane left running (`opencode service stop`): at
  cleanup it runs under the lane HOME, from that version on, only when that path under the lane
  home exists and the pid that JSON file holds under the key is a live process whose HOME or
  working directory is inside the lane home. ddflow sends no signal itself; what could not be
  ended is in the lane's final detail. Read by the kilo/opencode extension today (the generic
  lane: task DX-generic-lane-agent-service); a harness that declares neither is unchanged.
- **hooks:** `swarm.lanehooks` installs what the descriptor can host (a `--settings` file for a
  settings-arg harness, else the worktree's lease-checking git hook: level `detect`) and the
  template's `min_hooks` is judged on it.
- **instructions and prompt:** the lane's instruction text (identity, worktree, lease) goes in front
  of the seed pack on the prompt channel (`{prompt_file}` or stdin).
- **stream rules:** E5 rules come from `<[lanes].stream_rules_dir>/<harness>.toml` (`[[rule]]`
  tables: `when`, `emit`, `fields`). No file: the lane launches with no events and the launch notes
  it; conformance level 1 then cannot see `started`.
  A harness can also ship its own rules in the package (`ddflow/templates/streams.d/<harness>.toml`,
  HR-streams): a project file of the same name replaces it whole, and a harness with neither has none.
  Hermes ships the mapping its probes verified (2026-11-24, v0.23.3: the `system`/`init` line is
  `started`, `tool_use` is `tool`, a `result` line with an `error` is `error`, one without is `settled` with its tokens;
  the tool and success shapes were probed through the LAN DeepSeek endpoint only, and an unknown line is skipped, never fatal.
  A rule's `emit` may be a list of distinct events (`emit = ["usage", "settled"]`): one line then gives
  each, in order, with the same fields (`stream_map.map_line_all`; the lane reader records them all).
  A rule that emits `settled` may `carry = { text = "progress" }`: for an agent whose turn-end line
  has no answer of its own (codex `turn.completed`), `settled` gets the newest `progress` text since
  the last turn end (`stream_map.Mapper`, one per stream). Codex's packaged rules use it. A line too
  long to read drops what is held: no final text rather than an older message.
  A rule that emits `tool` may `expand = { path = "...", fields = { name = "tool" } }`: a line whose
  tool ran other tools (opencode 2.x's `execute`) lists them at `path`, and each follows as its own
  `tool` event marked `nested`. Such a call has no output of its own, so conformance and smoke match
  results in the outer output by their schema; a claim, heartbeat or gate record whose result was not
  returned grades `unavailable`, never passed.
  `progress` is an event with no other meaning than activity, so the idle watchdog sees the lane work.
  Claude ships rules for `-p --verbose --output-format stream-json` (AA-claude-stream-rules), checked
  against a recorded, redacted run (2026-11-26, claude 2.1.330, operator-consented; without `--verbose`
  claude exits 1 and prints nothing, so the descriptor's `[headless]` argv passes it): `system`/`init` is
  `started` (session id, model), an assistant `tool_use` block is `tool`, other assistant messages
  (thinking, text) are `progress`, the `result` line is `usage` (`cost` from `total_cost_usd`, so the
  budget stop and `lane.ended` read USD) and `settled` (final text), or `usage` and `error` when
  `is_error` is true or the subtype starts with `error`. In an `emit` list `settled` or `error` may only
  come last. A Read tool call and a turn-capped run (`--max-turns`, accepted though `--help` omits it:
  `error_max_turns`, exit 1) were recorded too; only a multi-block assistant line and an `is_error` result
  with a message are hand-written.

- **auth:** a template's `auth` is `route` (default: the route's key by env NAME, or keyless) or
  `harness_login` (AA-lane-native-auth, D-any-to-any-answers-2026-11-26): the operator-only
  `[lanes.auth].<harness>` file list (local layer only) is copied read-only (0400) into the lane's
  private home once a person consented to exactly that list (`ddflow lanes approve auth:<harness>`,
  an `approval.granted` under `lane-auth:<harness>`; `revoke-auth:<harness>` records a revocation, and
  the latest grant decides). The real home is only read; `cleanup` deletes the copies; the launch note
  and `doctor` name the files, never their contents. The route may be empty: the lane then runs the
  template's model (or the agent's default) with no key handed over (`services/lanes/auth.py`).

`ext.conformance(prep, params)` grades the lane (levels 1 to 7). Tests drive a stub binary that
execs `tests/fixtures/lane_driver/fake_agent.py`; `tests/test_lane_launch_generic.py` does so for a
claude -p shaped descriptor. A template written before the new fields (`autonomy`, `effort`,
`max_turns`) keeps its digest and its approval.

## opencode / kilo lane (SW-lane-opencode)

`ddflow/services/lanes/opencode.py`: `select()` resolves the binary (`DDFLOW_OPENCODE_BIN` / `DDFLOW_KILO_BIN`
from the machine-local environment, then PATH, then `~/.local/bin`; opencode first, kilo fallback) and says
which binary and version it used. `prepare()` writes the lane-private config under the lane home (provider,
ddflow MCP entry with the lane identity, instruction file, pre-tool plugin) and returns a `LaunchSpec`;
`conformance()` grades it. No `steer` or `usage` (unread); live smoke run is unavailable until the operator
consents. Read offline: opencode 1.19.0 and kilo 7.8.18 accept the provider, mcp and instructions entries and
list plugin files in `<home>/.config/<binary>/plugin(s)`; plugin event names are not read; `opencode acp`
exists (later transport).

## Detached lanes: the registry and the supervisor (XA-spawn-run)

`ddflow spawn --run` (`docs/ddflow/spawn-plan.md`) starts the lane in a supervisor process that
outlives its caller: it calls `lanes.launch`, copies every canonical event to a bounded events file,
passes the same stream to `budgetstop.enforce`, and writes the one `lane.ended` event
(`Launched.end_record`). One file per lane, `.ddflow/local/lanes/<lane>.json` (`services/lanes/registry.py`),
lets any later process find the supervisor pid (with its kernel start time), the agent pid, the master,
depth, budget and worktree; it is git-ignored and never holds a key value. The same file counts the
caps of the next run. SIGTERM to the supervisor stops the lane through the contract's `stop`.
