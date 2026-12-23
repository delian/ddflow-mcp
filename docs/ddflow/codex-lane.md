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
* the git pre-commit lease check in that worktree (detection at commit time);
* ddflow's merge and complete gates, and the supervisor's idle stop (`[lanes].run_idle_s`).

It has NOT:

* a blocking pre-tool hook: `[hooks].forbidden_commands` (kill, git stash/push/reset and the
  rest) is not enforced on its shell commands, and a write outside the lease globs is not refused
  when it is made;
* any sandbox, under `full_access`;
* the final message in `spawn status --result` (bug B87e0cab8a5);
* steering, resume, `max_turns`, `effort`, or a cost figure (codex reports tokens only).

Codex itself supports the hook. Probed offline on 0.172.0 with a canned local endpoint: a
`PreToolUse` hook in `$CODEX_HOME/hooks.json` fires for shell commands (`tool_name` `Bash`) and
for `apply_patch` (the patch text in `tool_input.command`), and exit 2 blocks the call, but only
with `--dangerously-bypass-hook-trust`; without that flag the hook is silently not run. ddflow
does not write this hook for a lane yet.
