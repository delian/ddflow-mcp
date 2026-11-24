# Delta: Hermes Agent (Nous Research)

The driver is `templates/drivers/implement-phase.md`. **Read it and follow it in full.**
Only the items below differ. Every fact is read from the vendor docs of Hermes v0.23.3 (2026-11-24;
`ddflow harness facts --agent hermes` lists each with its page, date and version range). Hermes is
pre-1.0 and breaks things most releases, and ddflow has **not** run it: nothing is installed without a
separate consent (D-hermes-and-memory-answers-2026-11-24). Hermes is driven as a **worker lane**
under ddflow's queue, never as the coordinator (its own Kanban board overlaps ddflow's role: do not
enable the kanban toolsets in an orchestrated lane).

1. **Iteration.** One one-shot run per task: `hermes chat --oneshot -Q` with the prompt from
   `-q "<text>"` or `--query-file PATH`; the run ends when the turn does. Across runs the handoff
   is the printed `ddflow next` and `ddflow cadence`. Exit codes: 0 completed, 1 failed, stopped
   partway or over the iteration budget, 130 interrupted (`hermes -z` differs: 2 is failure).
2. **Subagents.** Hermes has a `delegate_task` tool (flat by default, `max_spawn_depth` 1, children
   lose memory and clarify): give each child one claimed item. A child shares your MCP connection,
   so pass `as_agent` on every call to ddflow.
3. **Asking the operator.** Ask and stop. A headless run has no answerer, and unattended runs
   (`-q`, cron, webhook, API) **deny dangerous commands by default**: do not pass `--yolo`.
4. **File references.** Plain repository-relative paths.
5. **Where the rules live: the shadow warning.** Hermes loads exactly **one** project context file,
   the first that exists in this order: `.hermes.md` (and `HERMES.md`), `AGENTS.override.md`,
   `AGENTS.md`, `CLAUDE.md`, `.cursorrules`. **A repository that has `.hermes.md`, `HERMES.md` or
   `AGENTS.override.md` hides ddflow's block in `AGENTS.md` and `CLAUDE.md` from Hermes** (an
   `AGENTS.override.md` next to `AGENTS.md` replaces it), and this is not detected today:
   put the ddflow block in whichever of those files exists, or remove the shadowing file. ddflow
   never writes a `.hermes.md` itself, because it would shadow the project's own `AGENTS.md`.
   Files are scanned for prompt injection and a hit blocks the file; limits are in characters.
   Project skills are read from `.agents/skills` (and `.hermes/skills`) after `hermes skills trust`.
6. **Declare your model.** Hermes runs any provider's model (`-m`, `--provider`). Review
   independence comes from the model declared at session start, not from the harness.
7. **Memory and skills write by themselves.** Hermes's memory, background skill review and curator
   write unattended by default; a lane must not share a `HERMES_HOME` with another agent. Whether
   a worker can switch them off is **not verified** (P5).

## MCP registration

**There is no project-level file and no launch flag.** Hermes registers MCP servers only in the
user's `~/.hermes/config.yaml` (`HERMES_HOME` moves it) under `mcp_servers`, or with
`hermes mcp add`. Add ddflow there:

```yaml
mcp_servers:
  ddflow:
    command: "uvx"
    args: ["ddflow-mcp"]
```

Tools appear as `mcp_<server>_<tool>` (`mcp_ddflow_ddflow_brief`); a per-server `tools:` block
takes `include` / `exclude` globs.

**A launched lane gets ddflow without a flag.** The descriptor's `[mcp]` names the door
(`config_file = "config.yaml"`, `config_format = "yaml"`, `config_key = "mcp_servers"`,
`home_env = "HERMES_HOME"`), so `lanes.launch` writes ddflow's ONE server entry (and nothing
else; no key, no operator setting) into `<lane home>/ddflow-lane/home/config.yaml` (0600, in a
0700 directory) and starts the agent with `HERMES_HOME` pointing at that directory. The operator's
real `~/.hermes` is never read or written, two lanes never share a home, and the directory is
removed with the lane. This is covered by tests with a fake binary only: no Hermes was installed
or run, so that Hermes reads the file as the docs say is **not verified** (HR-probes).

## Hooks

Shell hooks live in `config.yaml` under `hooks:` (YAML, `command` run without a shell, `timeout`,
`fail_closed`) and get a Claude-shaped JSON object on stdin: `hook_event_name`, `tool_name`,
`tool_input`, `session_id`, `cwd`, `profile`, `extra`. **Exit code 2 blocks a `pre_tool_call`.**
The descriptor maps `on_session_start`, `pre_tool_call`, `post_tool_call` and `on_session_end`.
ddflow has no YAML hook writer, so it installs nothing: `ddflow hooks install` skips Hermes and the
ladder falls back to the first call and the instruction text. Each `(event, command)` asks for
consent once in a foreground `hermes chat`; unattended runs never ask, so pass `--accept-hooks` or
set `HERMES_ACCEPT_HOOKS=1`.

**Stopping.** Before ending for any reason (tokens running out, compaction, end of turn, a
person's stop) run `ddflow stop`; the driver's section 4 says what it does.
