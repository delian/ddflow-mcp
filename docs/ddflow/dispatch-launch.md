# Dispatch mode launch

`ddflow dispatch` proposes. With launch mode it also starts the lanes it plans, through the lane
backend registry (`ddflow/services/lanes/backend.py`), so one control session of any agent can
run lanes driven by any other (or by itself as subagents) with no agent name in a service.

Verbs: `ddflow dispatch --launch [--backend NAME]` (MCP `ddflow_dispatch launch=true backend=NAME`)
and `ddflow dispatch off|on|status` (MCP `switch=`).

A tick starts nothing unless all of these hold:

- `dispatch.mode = "launch"`. Operator-only: the committed file cannot set it; use
  `ddflow config --local --set dispatch.mode=launch`. Default `propose`.
- `dispatch.enabled` is true and the kill file (`dispatch.kill_file`) is absent.
  `ddflow dispatch off` creates the file: launching stops at once, lanes already running are
  untouched (`ddflow spawn stop` stops those).
- the plan admits the item (free slots, `schedule.max_parallel_tasks`, conflicts, quota and
  governor guards of the planner), at most `dispatch.launch_max` per tick.
- the template (the planned row's lane) exists in `swarm.launch_templates_file` and a person approved it at
  its CURRENT digest. An agent-written or edited template is never started.
- the backend (`--backend`, default `dispatch.backend`, operator-only) accepts the start; for `spawn`
  its own gate applies (`spawn.enabled`, caps, budget, key names). A backend refusal skips that row; the kill file is read again before each row.

Each tick records one `session.note` (source `dispatch.launch`); each started lane is on the lane
ledger and the registry like any other lane. Supervision of stopped lanes stays with
`ddflow dispatch` actions (resume/recover) and the watchdog.

Known limits (bug filed, not hidden): a lane already being started when `ddflow dispatch off` runs
is not recalled (the next row and tick are refused); a quota or governor pause is not a launch input
yet (P-governor.lane-guards owns it), so only the planner's own flow caps and the backend's start gate
stop a tick; a backend must itself verify the template it resolves (the spawn engine does).
