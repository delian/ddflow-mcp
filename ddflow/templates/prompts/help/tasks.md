# MCP Tasks: long calls answered with a handle

A gate run, a review or a job run can take minutes to hours. A client that supports the MCP Tasks
extension (`io.modelcontextprotocol/tasks`, stable at protocol revision 2026-07-28; spec
<https://modelcontextprotocol.io/specification/draft/basic/utilities/tasks>, schema in
<https://github.com/modelcontextprotocol/ext-tasks>) need not hold the call open: ddflow answers
`resultType: "task"` with a `taskId`, `pollIntervalMs` and `ttlMs`, and the client polls.

It is OFF by default. Turn it on with `[mcp].tasks = "auto"` and nothing else changes for any client
that does not declare the extension: a task is returned only to a client that declared the extension
in the `_meta` of that very request, on a 2026-07-28 connection. Every other client, and every older
revision, gets the plain result as before.

## What the client does

- `tools/call` of `ddflow_gate_run`, `ddflow_review` or `ddflow_job_run` answers the task at once.
- `tasks/get {taskId}` answers the state: `working`, `input_required` (an operator approval waits;
  `inputRequests` carries a fixed sentence, never the approval text), `completed` (with `result`, the
  call's own answer, secret-masked and bounded), `failed` (with `error`) or `cancelled`.
- `tasks/cancel {taskId}` stops the run's process; `tasks/update` is acknowledged (the only ask a task
  raises is answered through the approvals channel, not a tool result).
- The task id is the id of a detached ddflow job (`ddflow job list`): it survives a client reconnect
  and a server restart, and `ddflow job list` shows what the task runs.

## Settings

    ddflow config --set mcp.tasks auto        # off (default) | auto
    ddflow config --set mcp.task_ttl_s 3600   # how long a task id answers tasks/get
    ddflow config --set mcp.task_poll_ms 2000 # the pollIntervalMs asked of the client
    ddflow config --set mcp.task_max 4        # tasks running at once, past it a plain error

Or tell the agent: "return MCP tasks for long calls" and it runs `ddflow config --set mcp.tasks auto`
or the `ddflow_configure` MCP tool with `mcp.tasks=auto`. The file form is `[mcp]` `tasks = "auto"` in
`.ddflow/config.toml`. A task that is not wanted again: `ddflow config --set mcp.tasks off`.
