# Detecting which agent connected

When an MCP client connects (by `initialize`, or by `server/discover` with the client named in each
request's `_meta`), ddflow resolves it with `ddflow/services/agentdetect.py`:

| Signal | Read from | Strength |
|---|---|---|
| `hook` | the `--harness <id>` a hook command was installed with | certain |
| `client` | `clientInfo.name` against each descriptor's `[detect] client_names` (exact or glob, e.g. `grok-shell-*`) | medium |
| `env` | `[detect] env` variables, or the descriptor's `[env] session_id` variable | medium |
| `process` | command names in the server's ancestry against `[detect] process_names` | low |

The answer is `(descriptor id, version, confidence)`. Two signals agreeing give `high`; signals that
disagree keep the stronger one, say `low` and list the loser in `conflict`. A signal that fits two
descriptors (a host running several agents shares one `clientInfo`) names nobody. A client no
descriptor names is `generic`, whose ladder is `first-call`, `mcp-text`, `instruction text`.

The result is an observation, one row per distinct connection in the git-ignored
`.ddflow/local/agents_seen.jsonl`. It never proves the agent is onboarded and writes nothing else.

Knobs (`ddflow config --set agents.<key> <value>`, the file `[agents]`, or the MCP `configure`
action): `detect` (default true), `detect_max_rows` (200), `detect_process_depth` (6).
Example prompt: "set agents.detect_process_depth to 0 so only clientInfo and the environment decide".

Descriptors fill `[detect]` per agent with probe-verified facts (`ddflow harness show <id>`).
