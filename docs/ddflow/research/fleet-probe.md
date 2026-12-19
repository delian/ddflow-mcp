# Fleet probe: the installed Codex (FL-spike)

Probed 2026-12-19 against `codex-cli 0.172.0` (a Nix store build) on the operator's host.
The re-probe of 0.174.0 requested on 2026-12-07 is **unavailable**: only 0.172.0 is installed.

Method tags: **[live]** observed by running it; **[schema]** read from
`codex app-server generate-json-schema [--experimental]` output; **[strings]** found in the
binary's embedded strings (names exist, behaviour not run); **[docs]** the public subagent page
(learn.chatgpt.com/docs/agent-configuration/subagents, redirected from developers.openai.com);
**[unavailable]** could not be established. Nothing here is guessed. No auth file was read; no
repository code was sent (probes ran in an empty scratch directory with trivial prompts).

## 1. Install and PATH

- Binary: `/home/delian/.nix-profile/bin/codex` (store path `/nix/store/...-codex-0.172.0/bin/codex`).
  It is **not on the default PATH of lanes**. A Codex lane must either launch the absolute path or
  have `/home/delian/.nix-profile/bin` added to its PATH. Make the launcher take the binary path as
  a knob (`[agents.codex].binary` or similar), defaulting to a PATH lookup.
- Interactive shells here alias `ls` to a missing `exa`; scripts must use `\ls` or `command ls`.
- Auth is ChatGPT-account mode (`account/updated authMode=chatgpt`) held under `~/.codex`; lanes
  need the same `CODEX_HOME` (default `~/.codex`) or they are unauthenticated.

## 2. Command surface (0.172.0) [live]

Top level: `exec` (alias `e`), `review`, `login`, `logout`, `mcp` (client-side server management
only: list/get/add/remove/login/logout), `plugin`, `app-server`, `remote-control`, `sandbox`,
`debug`, `apply`, `resume`, `fork`, `queue`, `archive`, `delete`, `cloud` (experimental),
`exec-server` (experimental), `features`, `doctor`, `completion`, `update`, `agents`.

- **There is no `codex mcp-server` subcommand in 0.172.0.** `codex mcp-server --help` falls through
  to the interactive CLI help. The task body's "codex mcp-server tool names and arguments" is
  therefore **unavailable** here (the old `codex`/`codex-reply` tools are not offered by this
  build). Codex as an MCP *server* is not a usable lane transport; use `exec --json` or `app-server`.
- `codex features list` shows the flags: `goals` stable/true, `hooks` stable/true,
  `multi_agent` deprecated/true, `multi_agent_v2` stable/false, `guardian_approval` stable/true,
  `code_mode*` under development, `agent_message_board` under development.

## 3. `codex exec` (FL-codex-exec) [live unless noted]

Flags that matter: `--json` (JSONL events on stdout), `-o/--output-last-message FILE`,
`--output-schema FILE`, `-m MODEL`, `-s read-only|workspace-write|danger-full-access`,
`-C DIR`, `--add-dir`, `-c key=value` (TOML-parsed, dotted, repeatable), `-p NAME`
(profile v2: layers `$CODEX_HOME/<name>.config.toml`), `--ephemeral` (no session files),
`--skip-git-repo-check`, `--ignore-user-config`, `--ignore-rules`, `--strict-config`,
`--approve-for-me` (route approvals through automatic review), `--worktree`,
`--dangerously-bypass-approvals-and-sandbox`, `--dangerously-bypass-hook-trust`,
`--remote ADDR` + `--remote-auth-token-env` (attach to an app server), `exec resume|fork|review`.
`exec` has **no `--ask-for-approval` flag**; use `-c approval_policy=...`.

- With no prompt argument or `-` it reads the prompt from stdin; with a prompt and a non-TTY open
  stdin it prints `Reading additional input from stdin...` to stderr and waits for EOF. **A lane
  must redirect stdin from `/dev/null`** (or pass the prompt on stdin and close it).
- `approval_policy = "untrusted"` is **rejected**: `Error: approval_policy = "untrusted" is no
  longer supported; remove this setting` (exit 1). Valid config values seen: `on-request`, `never`
  (the app-server enum still lists `untrusted`, plus a `granular` object form [schema]).
- Event stream, exactly as observed (one JSON object per line):

  ```
  {"type":"thread.started","thread_id":"<uuid>"}
  {"type":"turn.started"}
  {"type":"item.completed","item":{"id":"item_0","type":"agent_message","text":"Hi!"}}
  {"type":"item.started","item":{"id":"item_1","type":"command_execution","command":"/bin/zsh -lc 'echo probe-ok'","aggregated_output":"","exit_code":null,"status":"in_progress"}}
  {"type":"item.completed","item":{"id":"item_1","type":"command_execution",...,"aggregated_output":"probe-ok\n","exit_code":0,"status":"completed"}}
  {"type":"turn.completed","usage":{"input_tokens":25080,"cached_input_tokens":13824,"cache_write_input_tokens":0,"output_tokens":6,"reasoning_output_tokens":0}}
  ```

  Event kinds seen: `thread.started`, `turn.started`, `item.started`, `item.completed`,
  `turn.completed`. Item types seen: `agent_message`, `command_execution`. Not observed (no such
  scenario run): `turn.failed`, `error`, file-change, mcp-tool-call, reasoning, plan items.
  The final message is the last `agent_message`; `usage` on `turn.completed` is the only token
  accounting and gives a per-turn figure for the lane's cost ledger. Exit code 0 on a completed turn.
- **Headless approval behaviour is not established.** In this container the Linux sandbox fails
  (`bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted`, also reported as a
  `configWarning` by app-server: bubblewrap needs user namespaces), so every `read-only` or
  `workspace-write` command died before the shell started and the model reported it in prose; no
  approval request was produced, so "does exec decline interactive approvals, and how is it
  reported" stays **unavailable**. With `-s danger-full-access -c approval_policy=never` the
  command ran. A lane on a host where bwrap works must re-probe; where it does not, the launcher
  needs `danger-full-access` (an operator decision) or the lane cannot run shell commands.
- Resume: `codex exec resume <id>|--last` keeps the thread (not exercised, `--ephemeral` used).

## 4. `codex app-server` (FL-codex-appserver) [live: initialize, thread/start, turn/start, dynamic tool]

- Start: `codex app-server --stdio` (default `stdio://`; also `unix://[PATH]`, `ws://IP:PORT`,
  `off`). WebSocket auth: `--ws-auth capability-token|signed-bearer-token`, `--ws-token-file`,
  `--ws-token-sha256`, `--ws-shared-secret-file`, `--ws-issuer`, `--ws-audience`. Also
  `app-server daemon start|stop|restart|bootstrap|version|...`, `proxy`, `generate-ts`,
  `generate-json-schema [--experimental]`, `--print-startup-config` (validate config, print
  requirements, do not start).
- Wire format: newline-delimited JSON-RPC; the `"jsonrpc":"2.0"` field may be omitted. Handshake:
  request `initialize {clientInfo:{name,version}, capabilities:{experimentalApi:true}}` ->
  result `{userAgent, codexHome, platformFamily, platformOs}`, then notification `initialized`.
  `experimentalApi:true` is required to use experimental fields (e.g. `dynamicTools`).
- Client requests (stable schema, 110 methods): `thread/start|resume|fork|archive|unarchive|
  delete|unsubscribe|list|read|loaded/list|turns/list|items/list|inject_items|compact/start|
  shellCommand|revert|name/set|metadata/update`, `thread/goal/set|get|clear`, `turn/start`,
  `turn/steer`, `turn/interrupt`, `review/start`, `model/list`, `config/read`,
  `config/value/write`, `config/batchWrite`, `configRequirements/read`, `config/mcpServer/reload`,
  `mcpServerStatus/list`, `mcpServer/tool/call`, `mcpServer/resource/read`, `command/exec` (+
  `/write`, `/terminate`, `/resize`), `fs/*`, `hooks/list`, `skills/list`, `plugin/*`, `account/*`.
  `--experimental` adds ~79 more (e.g. `process/spawn|kill`, `thread/queue/*`, `thread/search*`,
  `thread/settings/update`, `turn/settings/update`, `thread/backgroundTerminals/*`,
  `thread/guardianReview`, `project/*`, `remoteControl/*`).
- `thread/start` params (stable): `approvalPolicy`, `approvalsReviewer` (`user|auto_review|
  guardian_subagent`), `baseInstructions`, `developerInstructions`, `config` (free object),
  `cwd`, `ephemeral`, `model`, `modelProvider`, `personality`, `sandbox`, `serviceName`,
  `serviceTier`, `sessionStartSource`, `threadSource`. Experimental adds `dynamicTools`,
  `permissions`, `multiAgentMode`, `environments`, `runtimeWorkspaceRoots`, `historyMode`, `projectId`.
  Result `{thread:{id,environments:[{environmentId,cwd,...}],...}}`.
- `turn/start` params: `threadId`, `input:[{type:"text",text}]` (required), plus `approvalPolicy`,
  `sandboxPolicy`, `cwd`, `model`, `effort`, `summary`, `outputSchema`, `personality`,
  `approvalsReviewer`. Result `{turn:{id,rootTurnId,status:"inProgress",...}}`.
  `turn/interrupt {threadId, turnId}` and `turn/steer {threadId, expectedTurnId, input}` exist [schema]
  (interrupt not exercised live).
- Notifications observed [live]: `thread/started`, `thread/status/changed` (`active`/`idle`),
  `turn/started`, `item/started`, `item/agentMessage/delta`, `item/completed`, `turn/completed`,
  `thread/tokenUsage/updated`, `account/rateLimits/updated`, `mcpServer/startupStatus/updated`,
  `turn/moderationMetadata`, `configWarning`, `remoteControl/status/changed`. The schema lists 87
  server notifications in total (incl. `turn/diff/updated`, `turn/plan/updated`,
  `item/commandExecution/outputDelta`, `item/fileChange/outputDelta`, `hook/started|completed`,
  `thread/goal/updated`, `serverRequest/resolved`, `warning`, `deprecationNotice`).
- Server-to-client requests (10) [schema]: `item/commandExecution/requestApproval`,
  `item/fileChange/requestApproval`, `item/permissions/requestApproval`,
  `item/tool/requestUserInput`, `mcpServer/elicitation/request`, `item/tool/call`,
  `account/chatgptAuthTokens/refresh`, `attestation/generate`, legacy `applyPatchApproval`,
  `execCommandApproval`. Command approval params: `threadId, turnId, itemId, startedAtMs`,
  optional `command, cwd, reason, commandActions, proposedExecpolicyAmendment,
  proposedNetworkPolicyAmendments`; response `{decision}` with `accept`, `acceptForSession`,
  `acceptWithExecpolicyAmendment{execpolicy_amendment}`, and decline/cancel variants. A
  controller must answer every one of these or the turn blocks (no approval request was produced
  live because of the bwrap failure; shape is from the schema only).
- **Dynamic tool calls work [live].** `thread/start` with `dynamicTools:[{type:"function",name,
  description,inputSchema}]` (a namespace form with `tools:[...]` also exists) made the model call
  the tool: server notification `item/started {item:{type:"dynamicToolCall",tool,arguments,
  status:"inProgress"}}`, then server request `item/tool/call {threadId,turnId,callId,namespace,
  tool,arguments}`; reply `{id, result:{contentItems:[{type:"inputText",text:"ok"}],success:true}}`;
  then `item/completed` (status `completed`, durationMs) and the model finished. This is the
  clean way to give a Codex lane ddflow tools without registering an MCP server.
- Goal API [schema]: `thread/goal/set {threadId, objective, status, tokenBudget, origin}`,
  `thread/goal/get`, `thread/goal/clear`; notifications `thread/goal/updated|cleared`; `ThreadGoal`
  has `objective,status,tokenBudget,tokensUsed,timeUsedSeconds,createdAt,updatedAt`. `features.goals`
  is stable/true. Whether `/goal` works headless in `exec` was **not run**: unavailable.
- The app-server process exited at stdin EOF in the probe (no orphan found afterwards).

## 5. Config: where it is read, project-local config, profiles [live + strings]

- User config: `$CODEX_HOME/config.toml` (default `~/.codex`); `--ignore-user-config` skips it.
  `-c key=value` overrides per run (best route for a launcher; no file edits needed).
  `-p NAME` layers `$CODEX_HOME/<name>.config.toml` (profile v2).
- **Project-local config is honoured**: `<repo>/.codex/config.toml` was loaded
  (`codex mcp list` in the repo showed the `ddflow` MCP server; in an unrelated directory it showed
  none). It applies only where the project is trusted (`[projects."<path>"] trust_level =
  "trusted"` in the user config; `exec --trust` writes that). Whether a ddflow `.ddflow/worktrees/<item>`
  checkout inherits the main repo's trust is **unverified**; the worktree has no `.codex/`
  unless the launcher copies or generates it (the repo's `.codex/` is untracked), so a launcher
  should pass `-c` overrides or write the file into each worktree and trust it.
- Other project-scoped locations named in the binary [strings]: `.codex/agents`, `.codex/hooks`,
  `.agents/skills`, `AGENTS.md`; external-agent migration reads `.claude`, `.cursor`, `CLAUDE.md`.
- MCP servers (`[mcp_servers.<name>]`): `command, args, env, cwd, url, bearer_token_env_var,
  http_headers, env_http_headers, http_headers_helper, startup_timeout_sec, tool_timeout_sec,
  enabled, enabled_tools, disabled_tools, default_tools_approval_mode`, and per tool
  `[mcp_servers.<name>.tools.<tool>] approval_mode = "approve"` (names from strings; the repo's
  `.codex/config.toml` already uses `approval_mode = "approve"` for 5 ddflow tools).

## 6. Facts for Be8238800f6 (Codex lanes get no MCP approval mode)

- The key exists: per-tool `approval_mode` and server-wide `default_tools_approval_mode` are
  config keys in 0.172.0 [strings]; ddflow's own `.codex/config.toml` sets per-tool
  `approval_mode = "approve"` for only `ddflow_brief|next|session|show|claim`, so every other
  ddflow tool (gate, merge, complete, bug, task, ...) has no approval mode. The fix is to set
  `default_tools_approval_mode = "approve"` on the ddflow server (or enumerate all tools) in the
  generated config, and as a `-c mcp_servers.ddflow.default_tools_approval_mode="approve"`
  override for lanes.
- MCP tool annotations (`readOnlyHint, destructiveHint, idempotentHint, openWorldHint`) are read
  by Codex [strings]; the bug's theory that unannotated tools are not auto-approved is plausible
  but **not reproduced here**: a live MCP call through `exec` was not run because it would send
  ddflow queue data to the model provider. Status: **unavailable (needs operator consent or a
  stub MCP server)**. Accepted values of `approval_mode` besides `approve` were not enumerated.
- A third route needing no MCP at all is the app-server `dynamicTools` path in section 4, where
  the controller answers `item/tool/call` itself (no approval prompt appeared for the dynamic tool
  under `approvalPolicy:"on-request"`).

## 7. Subagents / multi-agent

- Config keys (strings + docs): `[agents] enabled` (default true), `max_concurrent_threads_per_session`
  (legacy alias `max_threads`; validated "must be at least 1"; default **not stated** by docs
  ("Codex chooses the default") and not run: unavailable), `max_depth` (key exists; documented
  as "V1 only; ignored by V2"; default unavailable), `default_subagent_model`,
  `default_subagent_reasoning_effort`, `job_max_runtime_seconds` (name exists in the binary; no docs),
  `interrupt_message` (default true). `features.multi_agent_v2.*` has `max_concurrent_threads_per_session`,
  `min_wait_timeout_ms`, `max_wait_timeout_ms`, `default_wait_timeout_ms`, `hide_spawn_agent_metadata`,
  `usage_hint_enabled` etc. `multi_agent` is deprecated (on), `multi_agent_v2` stable (off).
- Tools the model sees [strings]: `spawn_agent`, `send_message`, `followup_task`, `wait_agent`,
  `interrupt_agent`, `list_agents`, `close_agent`, `send_input`, `resume_agent` (matches
  `CollabAgentTool` enum in the schema: `spawnAgent, sendInput, resumeAgent, wait, closeAgent,
  sendMessage, followupTask, interruptAgent, listAgents`).
- `spawn_agents_on_csv`: **the string does not occur in the 0.172.0 binary**. What does exist is an
  `agent_jobs`/`agent_job_items` store (columns `instruction, output_schema_json, input_csv_path,
  output_csv_path, auto_export`; per row `row_json, status, assigned_thread_id, attempt_count,
  result_json, last_error`), so a CSV fan-out feature exists under another name. Its tool name and
  arguments are **unavailable**.
- Custom agent files (`.codex/agents/*.toml`, `~/.codex/agents/*.toml`; also `[agents.<name>]` with
  `description`, `config_file`, `nickname_candidates`): required `name`, `description`,
  `developer_instructions` (loader errors confirm); optional `nickname_candidates` (non-blank,
  unique, ASCII letters/digits/space/-/_), `model`, `model_reasoning_effort`,
  `model_reasoning_summary`, `model_verbosity`, `features.*` (shell_tool, apps, plugins, memories,
  request_permissions_tool = false), `skills.*` [docs]. `sandbox_mode`, `approval_policy`,
  `model_provider`, `mcp_servers` are ignored in an agent file [docs].
- Inheritance [docs]: sandbox and approval settings of the parent turn, provider and MCP servers,
  skills (restrictable), service tier. A subagent therefore cannot be given a different sandbox or
  extra MCP servers: ddflow tools must be available in the parent.
- Hooks: events `PreModelRequest, PreToolUse, PermissionRequest, PostToolUse, PreCompact,
  PostCompact, SessionStart, SessionEnd, SubagentStart, SubagentStop, Interrupt` [strings];
  `--dangerously-bypass-hook-trust` implies hooks need persisted trust. **Whether hooks fire for
  subagent tool calls is unavailable** (not in the docs page; not run).

## 8. Items the 2026-12-07 addendum asked for

- `codex exec` declining interactive approvals: **unavailable** (sandbox failure, section 3).
- thread/goal API: schema recorded (section 4); live use not run.
- `codex --cloud` / `codex cloud`: command exists (`[EXPERIMENTAL] Browse tasks from Codex Cloud
  and apply changes locally`); not run (needs network task submission); unavailable.
- `/goal` headless: unavailable. Re-probe 0.174.0: unavailable.

## 9. What the downstream items need (summary)

- FL-codex-exec: absolute binary path knob; `</dev/null` stdin; `--json`, `--ephemeral` optional,
  `-o` for the last message; parse `thread.started.thread_id` for resume; tokens from
  `turn.completed.usage`; treat a missing `turn.completed` as failure; pass config with `-c`;
  sandbox choice is an operator decision where bwrap is unavailable.
- FL-codex-appserver: stdio JSON-RPC handshake with `experimentalApi:true`; must answer
  `item/*/requestApproval`, `item/tool/call`, `item/tool/requestUserInput`,
  `mcpServer/elicitation/request`; `dynamicTools` is the in-process ddflow tool route;
  `turn/interrupt` and `turn/steer` for cancel and nudge.
- Be8238800f6: set `default_tools_approval_mode`/per-tool `approval_mode` for every ddflow tool.
