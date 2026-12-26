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
3. **Asking the operator.** A headless run has no answerer, and unattended runs (`-q`, cron,
   webhook, API) **deny dangerous commands by default**: do not pass `--yolo`. There, print the
   request (id, digest, expiry and what waits for it), never run the refused act, and end with
   `ddflow pause ITEM --note 'waits for the operator' --next 'ddflow wait --approval ID'`: that
   ends the run. Elsewhere no chat answer is read from this harness. Post the request at once in
   a plain message with the command the operator runs in their own terminal,
   `ddflow approvals approve ID --digest DIGEST` (or `deny`; for a question
   `ddflow approvals answer ID --text ...`). A tier-3 act cannot be approved this way: the
   operator runs the refused act there themselves (`ddflow approvals show ID` names it). Say
   when it expires and what waits for it, and keep working. Wait in the background with
   `ddflow wait --approval ID`; with no background jobs, look at `ddflow approvals show ID`
   between steps, and wait in the foreground only when nothing else is left to do. While it is
   open, repeat it at the end of your turn. A turn that ends with it open leaves the way to
   resume: `ddflow pause ITEM --note 'waits for the operator' --next 'ddflow wait --approval
   ID'` (ITEM is the task that waits).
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

## Hermes as a worker lane (HR-lane-driver)

`ddflow spawn --run` launches Hermes through the generic path, from the descriptor alone (no Hermes-specific
code). What a lane is handed, all from `[headless]` and `[mcp]`:

- `hermes chat --oneshot -Q --query-file <prompt file> --provider custom --base-url <route endpoint> -m <served
  model> --max-turns <cap> --reasoning <effort> -t terminal,file,code_execution,todo,ddflow --format
  stream-json`, started in the lane's WORKTREE (a one-shot runs in its process cwd: probed 2026-11-24).
- **A turn cap every time** (`max_turns_default = 40`, or the template's `max_turns`): Hermes's own
  `agent.max_turns` is unlimited by default (probed), and `--max-turns` does bound a run (probed on the LAN
  DeepSeek endpoint: one tool call, then exit 1).
- **Toolsets without kanban** (A9), and without delegation, memory and web on purpose: `delegation` runs up to
  10 children at 250 iterations each that ddflow's caps cannot see (ORC-subagent-attribution); `memory` writes
  unattended. `ddflow` is the lane's MCP server toolset. The exact combination was never run in one command.
- `--reasoning` comes from the template's `effort`; the LAN DeepSeek endpoint refuses Hermes's default
  (HTTP 400), so a template for it sets `effort = "high"`.
- A **lane-private `HERMES_HOME`** under the lane's private files with ONE `config.yaml` holding ddflow's MCP
  entry (HR-lane-mcp-inject); a one-shot reaches it as `mcp__ddflow__<tool>` (probed 2026-11-25). The first run
  of a new home prepares its runtime from PyPI (about 20 s and 480 MB, probed): the idle bound
  (`[lanes] run_idle_s`, default 900) tolerates it. A copied home is refused (absolute paths) and a lane
  without network needs a pre-warmed one (a home is warmed by the operator, never by this tool).
- Stream: `started`, `tool` (also MCP calls) and `settled` with the tokens (`templates/streams.d/hermes.toml`).
  A silent lane (a 429 retried inside Hermes for ten minutes a time) is stopped by `run_idle_s` and recorded
  `idle_timeout`; exit 75 is `transient` (HR-exit75); stop is SIGINT, then the stop after `stop_grace_s`.

**What the sandbox does not confine.** A Hermes terminal backend (local, Docker, SSH, ...) confines only the
terminal and file tools' commands: the agent process, its MCP servers and hooks run on the HOST, so the
lane's worktree, lease and ddflow's guards stay the boundary. Hermes's own subagents are flat (depth 1) and
invisible to ddflow's caps and budget (gap: ORC-subagent-attribution, PRF-budget-spine). A lane's credentials:
a single-use rotating refresh token is never copied into a lane home, and `~/.ssh`, `~/.aws`, `~/.kube` and
`~/.netrc` are not given to lanes (the owner of that default is P-safeguards.defaults: not built here).
