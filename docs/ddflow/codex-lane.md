# Supervised Codex lanes

A Codex lane is an ordinary spawned lane: `ddflow spawn --run --template <name> --item <id>`,
or the `codex-exec` lane backend (`docs/ddflow/lane-backend.md`), which takes codex templates
only. The agent is `codex exec --json` (checked on codex-cli 0.172.0), one turn, with a private
HOME and `CODEX_HOME`, ddflow's MCP server in that home's `config.toml`, and the item's brief on
stdin.

## The template

In the machine-local `.ddflow/local/lane-templates.toml`:

```toml
[template.codex-chatgpt]
harness = "codex"
family = "openai"
auth = "harness_login"
full_access = true                # leave out for Codex's workspace-write sandbox
budget_usd = 1.0
price_in = 0.0                    # a subscription login has no per-token price
price_out = 0.0
trust = 1
```

`model` is optional (left out, Codex uses its own default). `route` is only for an API-key lane.

## What a person does once

1. Name the login file, in the local layer (the knob is operator-only):
   `[lanes.auth]` with `codex = ["~/.codex/auth.json"]`.
2. Consent to the pass-through: `ddflow lanes approve auth:codex`.
3. Approve the template: `ddflow lanes approve codex-chatgpt`.

The login file is copied read-only (mode 0400) into the lane's `CODEX_HOME` and removed with the
lane. ddflow copies the bytes; it never prints or records them.

Not verified: what Codex does when it has to refresh the ChatGPT token inside a lane. The copy is
read-only, and a refresh that rotates the refresh token could log the operator's own session out.

## Sandbox

`full_access = true` runs `codex exec --sandbox danger-full-access`, with Codex's sandbox OFF: the lane can run any command and write anywhere
your user can. It is taken only when the approved template says so, and only in a linked git
worktree; the launch note says so. The worktree check says where the lane STARTS. It does not
confine what the lane writes.

## Guards a Codex lane has, and has not

It has:

* the item's claim in its own worktree and branch;
* a blocking `PreToolUse` hook in the lane's `CODEX_HOME/hooks.json`: shell commands are judged
  against `[hooks].forbidden_commands`, `apply_patch` edits against the lease globs, and the
  question tool is filed as a ddflow question;
* the git pre-commit lease check in that worktree;
* ddflow's merge and complete gates, and the supervisor's idle stop (`[lanes].run_idle_s`).

It has NOT:

* a lease check on a file written by a shell command (redirect, `sed -i`, a script): only the
  commit check sees it, and it sees nothing outside the worktree;
* a check on `write_stdin`: text typed into a shell that is already running is not judged;
* a guard that fails closed: the hook allows the call when its own check crashes;
* any sandbox, under `full_access`. The hook matches command text; it is not containment;
* the final message in `spawn status --result` (bug B87e0cab8a5);
* steering, resume, `max_turns`, `effort`, or a cost figure (codex reports tokens only).

## What was probed

Offline, codex-cli 0.172.0 against a canned endpoint on 127.0.0.1, no login, no model
(2026-12-23): the hook in `$CODEX_HOME/hooks.json` fires for shell commands (`tool_name` `Bash`,
`tool_input.command`) and for `apply_patch` (`tool_name` `apply_patch`, the patch text in
`tool_input.command`); exit 2 blocks the call. It runs only with
`--dangerously-bypass-hook-trust`; without that flag it is silently not run. A hook file inside
the untrusted worktree (`.codex/hooks.json`) did not run even with the flag.

The lane's `config.toml` marks ddflow's server `required = true`. Without it Codex starts the first
turn while the server is still starting (about 2 s), and a search for its tools then finds none.
With it, the first `tool_search` returned the `mcp__ddflow` namespace (same probe setup, model
metadata of `gpt-5.5`, which defers MCP tools behind `tool_search`).

## Ports and adapters

No new port. The launch is the service layer: the child process and its stream go through the
`Lane` driver (`services/lane_headless`, over `infra.proc`), the linked-worktree check through
`adapters.git`, the login copies through `adapters/fsio_beneath`, the config file through
`services/lanes/home_config` (`adapters.toml`, `infra.fsio`), the consent through the `approval`
primitive. The `codex-exec` backend (`api/lane_backend_codex_exec.py`) only calls the spawn API.
