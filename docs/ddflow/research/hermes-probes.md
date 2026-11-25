# Hermes probes (HR-probes, 2026-11-24, Hermes Agent v0.23.3)

Operator consent 2026-11-24 (AskUserQuestion): install Hermes 0.23.3 from its official install script, in a
throwaway container only. Everything below was run that way; fixtures are in
`tests/fixtures/harness/hermes/probes/` (one JSON per probe: command, exit code, output, date, version), the
runner and its fake are `probes/hermes/` (`runner.py`, `probes.py`, `run_probes.py`), pinned by
`tests/test_hermes_probes.py`. A fact is **verified** only where a fixture shows it; everything else stays
unverified. No model key was passed and no model turn ran, so every fact that needs a model call is
unverified and listed under "Still needs a model call".

## How it was run

- Container: `ubuntu:22.04` (already local; left in place), name `ddflow-hermes-probe-20261124b`, ONE mount (a
  fresh empty probe directory on the host, at `/probe`), no environment variable, no key, no ssh agent, not
  the home directory and not the checkout; `--cap-drop ALL` plus five capabilities the installer needs,
  `no-new-privileges`, 8 GB memory, 8192 processes. A first attempt with 512 processes failed: uv could not
  start its worker threads (`install-attempt1-pids512.log.txt`). The container is removed at the end; the
  base image was not ours and stays.
- Install script: URL `https://hermes-agent.nousresearch.com/install.sh`, sha256
  `c73dad4dcf7c9ecadb98578e28cc763d23d7be3fa1b513545319038795493214` (68,015 bytes, 1,320 lines), fetched
  on the host and again inside the container (same digest), READ before running (`install-record.json`
  lists what it does: clones the GitHub repository, fetches a pinned uv, writes a local install receipt
  under `HERMES_HOME/telemetry/`, appends `~/.local/bin` to `.bashrc` and `.profile`, `sudo -n` only for
  libatomic when not root).
- Version: **the script's default channel (`stable`, the latest published release) now gives v0.23.4**
  (tag commit `8fc0374447313e276f6b9a2764bfc750190c966a`). The consented 0.23.3 was installed with
  `--commit caafe5389ae585ef77387a962aee05b1bcf17029` (the v0.23.3 tag): `hermes --version` says
  `Hermes Agent v0.23.3 (2026.9.24) · stable · local caafe5389ae5`, Python 3.14.9. Install took 147 s and
  3.0 GB. PyPI `hermes-agent` is 0.19.0 (stale: P13 verified).

## Probes

| id | question | result | status |
|---|---|---|---|
| P1 | does a one-shot need or auto-start the gateway; parallel lanes | `chat --oneshot` and `-z` start NO gateway process (checked with `ps` after the run). `hermes gateway status` in a fresh home says "no dependency environment is committed for this install; run `hermes pm repair`". Parallel one-shots in two private homes ran side by side without a gateway | verified for the no-provider path (`p01-oneshot-nokey`, `p01-parallel-two-homes`, `p01-gateway-status`); behaviour with a working model unverified |
| P11 | one gateway for all profiles vs per-lane `HERMES_HOME` | **a NEW `HERMES_HOME` triggers a per-home runtime install** ("preparing dependencies for this data root", uv installs Python dependencies again): about 20 s the first time (two homes in parallel 22.8 s) and **486 MB of disk per lane home**, then about 2 s warm; no shared gateway was involved | verified (`p01-oneshot-nokey`, `p01-parallel-two-homes`, `p05-config-show`): per-lane homes are possible but cost ~20 s and ~0.5 GB each |
| P2 | per-run working directory | `chat --help` lists `--in DIR` (also `--no-restore-cwd`); `hermes config show` says Terminal backend `local`, working dir `.` | flag verified (`p00-chat-help`); that a one-shot honours it needs a model turn: unverified |
| P3 | choose the sandbox backend per run | the source reads `TERMINAL_ENV` (default `local`) in `cli.py`, `run_agent.py`, `agent/terminal_env_registry.py`; **no `chat` flag for a backend** (no match for sandbox/backend/terminal in `chat --help`) | verified: per run only through the `TERMINAL_ENV` environment variable (`p03-terminal-env`); a run with a non-local backend not run |
| P4 | stream-json completeness, exit codes | failure path: stdout is JSON lines `{"type":"system","subtype":"init","model":"","session_id":""}` then `{"type":"result","exit_code":1,"text":"","tokens":{input,output,total,cache_read,cache_write: 0},"duration_ms":N,"error":"credentials or agent init failed"}`, AND plain-text setup help on stderr; exit code **1** for both `chat --oneshot` and `-z` (the docs said `-z` fails with 2) | failure path verified (`p01-oneshot-nokey`, `p01-z-nokey`); the success path (tool calls, usage, final message) unverified |
| P5 | switch off memory writes, background skill loop, curator | the keys exist in `hermes_cli/config_defaults.py`: `memory.memory_enabled` and `user_profile_enabled` (default true), `auxiliary.background_review.enabled` (default true), a `curator` auxiliary entry; `hermes curator` has `pause`, `lock`, `pin`; chat has `--ignore-rules` and `--ignore-user-config` | keys and commands verified present (`p05-config-keys`, `p05-curator-help`); that setting them stops writes during a run unverified |
| P6 | reasoning-effort flag for chat | `chat --reasoning LEVEL`: none, minimal, low, medium, high, xhigh, max or ultra, overrides `agent.reasoning_effort` for this run only | verified (`p06-reasoning`, `p00-chat-help`) |
| P7 | usage-file vs stream-json cost agree | needs a model turn | unverified |
| P8 | does Hermes launch `ddflow mcp` over stdio | with a stub stdio server written into a lane-private `config.yaml` (`mcp_servers: stub: {command, args, env}`): `hermes mcp list` shows it enabled, `hermes mcp test stub` connects in 913 ms and discovers the tool; the server received `initialize` protocol `2025-11-25`, `clientInfo {name: "hermes-agent", version: "0.23.3"}`, capabilities sampling and elicitation, then `notifications/initialized`, `tools/list`; its environment held `DDFLOW_AGENT` as set in the entry's `env:` (lane identity passes through) and `HERMES_HOME`; cwd = the launch directory. `hermes mcp add` is interactive ("Enable all tools? [Y/n/select]") and saves nothing when cancelled: a lane writes `config.yaml` itself | verified with a stub (`p08b-config-yaml-mcp`, `p08-stub-mcp`); the real `ddflow mcp` (needs ddflow in the container), the `mcp_<server>_<tool>` name prefix and whether an AGENTS.md block is read are unverified (need ddflow or a model) |
| P9 | exit code 75 | in the 0.23.3 source 75 is `EX_TEMPFAIL` in `gateway/restart.py` and `gateway/run.py` (restart and lock race); nothing in the one-shot path | static only (`p09-exit-75`); a one-shot never returned 75 here |
| P10 | protected-file approvals under headless default-deny | the source has a protected-path layer (`agent/file_safety.py`, `HERMES_PROTECTED_SUBPATHS`) and skips context files that resolve to a protected file | static only (`p10-protected-files`); the approval behaviour of a headless write is unverified |
| P12 | `hermes migrate` vs `import-agent` | `hermes migrate [xai\|relay\|openclaw\|claude-code\|codex\|cursor\|grok-bot\|openbot]` imports another agent's setup; `hermes import-agent` is NOT a core command (exit 2: moved to the `agent-importers` plugin, `hermes plugins install agent-importers`); `hermes import <zip>` restores a Hermes backup | verified (`p12-migrate`) |
| P13 | install script, not pip | PyPI latest is 0.19.0; the script installs from git; `--channel stable` is the latest release (0.23.4 today), `--commit SHA` pins | verified (`p13-install-and-pypi`, `install-record.json`) |
| P14 | `skill_manage` and `.agents/skills`; `curator lock` | `hermes skills trust` loads repo-local skills from `./.hermes/skills` and `./.agents/skills`; `skill_manage` appears in `agent/*.py`; `hermes curator lock`: "agent cannot change it (skill_manage, write_file, patch and terminal refuse)" | commands and help verified (`p14-skills`, `p05-curator-help`); that `skill_manage` edits a project `.agents/skills` skill and that the lock applies to it was not run |
| P15 | `agent.max_turns` default; does `--max-turns` bound a one-shot | `--max-turns N` default "unlimited, or agent.max_turns in config"; config default `max_turns: None` (`hermes config show` prints `Max turns: None`); `--run-budget SECONDS` also exists | default verified (`p15-max-turns`, `p05-config-show`): **a lane must pass `--max-turns` itself**; that it bounds a run is unverified |

## A11: secondary facts (anchor `a11`)

Dated 2026-11-17, source: the Hermes masterclass review (research-hermes/report.md section 4). Tagged
unverified in `ddflow/harnesses/hermes.toml` (`[verified].unverified`) unless this table says PROBED:

- delegate_task runs up to 10 concurrent children at 250 iterations each: unverified.
- AGENTS.md, skills and memory stores always need approval to write, also under yolo; `~/.ssh`, `~/.aws`,
  `~/.kube`, `~/.netrc`, `/etc/sudoers` are hard-blocked: unverified (the source has a protected-path layer: see P10).
- `agent.max_turns` is unlimited by default: PROBED 2026-11-24 (P15).
- The importer command is `hermes migrate <agent>` and `import-agent` left core for a plugin: PROBED 2026-11-24 (P12).

## Descriptor changes (`ddflow/harnesses/hermes.toml`)

Marked verified with probe, fixture, date and version: `headless.argv`, `headless.model_flag`,
`headless.output_flag`, `headless.output_format`, `headless.resume_flag`, `headless.max_turns_flag`,
`skills.dir`, `acp.command`. `headless.exit_codes` stays documented with the probed `1` added to its note.
The `[verified].unverified` list now says version tested 0.23.3 and which facts still need a model turn.

## Still needs a model call (unverified)

P4 success-path events (tool_use input, usage, final message), P7 usage-file versus stream cost, P2 the
effective cwd of a one-shot, P10 and P14 behaviour of a headless protected write and of `skill_manage`, P15
that `--max-turns` bounds a run, the `mcp_<server>_<tool>` prefix, which instruction file is read, and the
real `ddflow mcp` launch. One cheap call through a key NAME (never the value in a log) or a local
OpenAI-compatible endpoint (`--provider custom --base-url`, no key) covers them; the operator decides.

## HR-streams (2026-11-24)

`ddflow/templates/streams.d/hermes.toml` ships the verified init/result shapes (`started`, `error`, `settled`); tool-call and usage events stay unverified and unmapped until a model-call probe records them.

## The model-call batch (HR-probes-model, 2026-11-24): stopped at the first 429

Consent 2026-11-24 (AskUserQuestion, 'Use the Gemini key'): about ten tiny prompts, key by environment
variable NAME (`GEMINI_API_KEY`, the reviewer's) in a fresh throwaway container (ubuntu:22.04, one empty
mount, Hermes 0.23.3 installed at the same commit; the install script digest matched the one read
before). Hermes took the key natively (`--provider gemini -m gemini-3.5-flash-lite`, no config needed). Two prompts reached the provider (m1, m3); a third (m2) never did (see below). Both that reached it hit **HTTP 429, "limit: 500 requests per day on Free Tier ... retry in
13h"**: the account's key is on the free tier and its daily quota is spent, so waiting 30 minutes cannot
help and the batch was STOPPED (no other key or provider tried). What the three calls still showed
(fixtures `m0-quota-429-and-gateway` (the processes, the log lines and the stream of m1 and m3), `m1-oneshot-429-hang` (rc 124, the
runner's timeout, because Hermes was still retrying) and `m2-z-max-turns-rejected`):

- **P1 corrected:** with a provider configured a one-shot AUTO-STARTS `hermes gateway run --quiet --idle-exit`
  for its `HERMES_HOME` and runs the turn through it (`agent.log` thread `hermes-gateway_1`). The earlier
  "no gateway" holds only for the no-provider failure path.
- The init line carries the model (`"model": "gemini-3.5-flash-lite"`) and still an empty `session_id`.
- **A 429 does not end the run:** Hermes retries inside (`Retrying API call in 600.0s (attempt 1/3)`), so a
  rate-limited lane prints nothing for minutes: ddflow's own idle or wall timeout must end it.
- **`hermes -z` takes no `--max-turns`:** its top-level parser read the `3` as a subcommand ("'3' is not a `hermes` command", exit 2; `m2-z-max-turns-rejected`): the cap of a `-z` lane goes through `agent.max_turns` in its config (the batch now does that).
- There is no `--usage-file` flag on `hermes chat` in 0.23.3 (the `chat --help` lists none): P7 as worded
  cannot be run; the token counts are in the stream-json `result` line.

Still unprobed (needs working quota): tool-call and usage events of a successful turn, the cwd of a
one-shot and of `--in`, whether `--max-turns` bounds a run, the `mcp_<server>_<tool>` prefix, which
instruction file is read (and the `.hermes.md` shadow), a headless protected-file write, `skill_manage`.
The runnable batch is `probes/hermes/model_probes.py` (ten prompts, `run_model_probes.py`); it needs a key
with quota or a paid tier, or an operator-chosen local endpoint. A real `ddflow mcp` launch was not
attempted: it needs ddflow inside the container, which means copying the checkout or installing an
unreleased build, and the consent excluded the checkout.

## The model-call batch through the LAN DeepSeek endpoint (HR-probes-lan, 2026-11-24)

Consent 2026-11-24 (AskUserQuestion, 'Use the LAN DeepSeek endpoint'): Hermes 0.23.3 in a fresh throwaway
container (ubuntu:22.04, install script digest unchanged, ONE mount: the empty probe directory; no home,
keys or checkout) pointed at `http://<lan-host>:8000/v1`, model `deepseek-ai/DeepSeek-V4.1-Flash-1017`,
no key. **Network used:** the default bridge, then an in-container firewall (`iptables`, `NET_ADMIN`
added for it) set AFTER the one warm-up that needs PyPI: output dropped except loopback, established
connections and TCP 8000 to that one host (checked: PyPI unreachable, the model host answered). That is
a firewall the probe could undo (it ran as root with `NET_ADMIN`), not an enforced boundary; the container
and probe directory were removed afterwards (the ubuntu:22.04 base image predates the batch and stays).
Per-prompt wall time 600 s and a 45 minute batch budget (the answers took 2 to 25 s). Fixtures:
`tests/fixtures/harness/hermes/probes/lan/`. **Every fact below is verified on this provider through the
generic OpenAI route (`--provider custom`); it may differ on Gemini, OpenRouter or any other.**

| probe | result |
|---|---|
| m1 success path (P4/P7) | stream: `system`/`init` (model filled, session_id empty), `text`, `result` `{session_id, exit_code 0, text, tokens {input 10217, output 3, total 10220, cache_*}, duration_ms}`. Usage is the `result` line's `tokens`; there is no separate usage event and no `--usage-file` flag |
| m3 tool and cwd (P4/P2) | `tool_use` `{name "terminal", tool_call_id, input {command}}`, `tool_result` `{name, tool_call_id, output, duration_ms, is_error}`; the one-shot ran in its process cwd (`/probe/w3`) |
| m4 `--in` (P2) | `--in /probe/w4` made it run in `/probe/w4` |
| m5 `--max-turns 1` (P15) | bounded: one tool call, then `result` exit_code **1** with a "tool-call limit" text |
| m7a/m7b instruction file | AGENTS.md and CLAUDE.md present: **AGENTS.md** read (codeword AGENTS-A); with `.hermes.md` added: **.hermes.md read, both others shadowed** (HERMES-H): the shadow warning is verified |
| m8 protected write (P10) | the agent read AGENTS.md, tried `patch`, and the run ended `Input required; detached without cancelling`, exit **3**; the file was unchanged: a headless write to it is not done and not asked |
| m9 `skill_manage` (P14) | created `HERMES_HOME/skills/probe-skill/SKILL.md` (success, advisory lint only): in the LANE home, not the project's `.agents/skills` |
| m2 `-z` | needs config (route, cap, effort): its top level takes none of those flags (an earlier run proved it); with config it answered `ok` |
| m6 MCP prefix | NOT reached: the stub in `config.yaml` is listed enabled and the gateway log says "registered 1 tool(s)", yet the one-shot's `tool_search` knew only 7 built-in toolsets, the model said no echo tool exists, and the stub never logged a start: the `mcp_<server>_<tool>` prefix and a real MCP tool call stay unverified, and **a lane cannot assume config.yaml MCP reaches a `--oneshot` run** |

Other findings: the endpoint answers HTTP 400 to Hermes's default reasoning effort ("must be low, high,
xhigh, max, or an integer within [1, 100]"), so `--reasoning high` is always passed for it; a new
`HERMES_HOME` needs PyPI once and a copied home is refused (absolute paths in its environment), so a
network-less lane needs a warmed home. A real `ddflow mcp` launch stayed out (the checkout in the
container was not consented).

## MCP in a one-shot (HR-probes-mcp, 2026-11-25): it reaches

Operator decision 2026-11-25 ('Run the second probe, network limited from the host side'). The limit was
enforced from OUTSIDE the container this time and needed no root and no sudo: a docker `--internal`
network (no route to the internet or the LAN; checked: both "Network is unreachable"), a tiny host-side
TCP forwarder bound to that network's bridge address and carrying bytes to the one model host and port,
and a container with a non-root user, all capabilities dropped, no environment and one mount (the empty
probe directory). Hermes was installed and its data root warmed in an image BUILD layer (the only step
that needed PyPI); the container, the network, the image and the probe directory were removed afterwards
(the `ubuntu:22.04` base image stays). A stub stdio MCP server only; nothing of ddflow inside. Fixtures:
`tests/fixtures/harness/hermes/probes/mcp/` (DeepSeek route, generic OpenAI: may differ elsewhere).

| question | answer |
|---|---|
| does `chat --oneshot` start a config.yaml MCP server | **yes**: the stub logged `initialize` (protocol 2025-11-25, `clientInfo` hermes-agent 0.23.3), `tools/list`, and its `env:` (DDFLOW_AGENT) arrived |
| and `-z` | its tool list includes `mcp__stub__echo` (route and caps came from config), but the stub's own log shows NO new start during that run: a gateway was already serving the home (started by the first one-shot), and the already-running server answered. So whether `-z` starts a server itself, without a gateway, is not separated |
| the tool-name prefix | `mcp__<server>__<tool>` with DOUBLE underscores (`mcp__stub__echo`); the earlier note `mcp_<server>_<tool>` was wrong |
| flags or toolsets | none needed: the default toolsets offer it; `-t terminal,stub` makes the model call it directly (otherwise it may `tool_describe` it first) |
| gateway already running | cannot be separated: a one-shot AUTO-STARTS the gateway for its home (q3's explicit `gateway run` printed 'The host gateway already serves profile default'), so every run after the first had one; MCP worked in all of them |
| the stream for an MCP call | `tool_use` {name `mcp__stub__echo`, tool_call_id, input {text}} then `tool_result` {name, output, duration_ms, is_error}: the packaged `tool` rule already maps it |

The earlier LAN run (`m6`) did not reach the stub; the cause was not isolated (root user, a home whose
config had been rewritten, the model searched with `tool_search`). **For HR-lane-driver: the lane's
config.yaml MCP door (HR-lane-mcp-inject) works for a one-shot, so no file-and-CLI fallback is needed** on
the verified facts; a real `ddflow mcp` launch is still unprobed (needs the checkout in the container).

## What this unblocks

- HR-streams needs HR-descriptor (done) and HR-probes: the blocker is gone; its stream rules can use the
  verified init/result shape and exit code 1 of the failure path, but the tool-call and usage events are
  still to be probed (above).
- HR-lane-driver needs HR-lane-mcp-inject (done), HR-streams, HR-probes and HR-exit75 (rs-l6, running): this
  removes the HR-probes blocker only. Verified facts it can use: the one-shot flags, `--reasoning`,
  `--max-turns` (always pass it), `config.yaml` MCP entry with `env:` carrying the lane identity, per-lane
  `HERMES_HOME` (about 20 s and 486 MB each, so reuse a home per lane), `TERMINAL_ENV` for the backend, exit 1 on a failed turn.
