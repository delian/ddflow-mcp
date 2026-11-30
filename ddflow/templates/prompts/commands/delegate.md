Delegate {% if scope %}`{{ scope }}`{% else %}the work the operator names{% endif %} to another coding agent through ddflow, and keep track of it until its result is back.

You are the **master**. ddflow plans and, where allowed, starts and supervises the worker; you never improvise a launch command. Whatever harness you run in (Claude Code, Kilo, opencode, Hermes, Codex, ...), the steps are the same: the plan is computed for YOUR harness and the worker's, so read it rather than assuming.

## 1. Pin down what is delegated

- One ddflow item per worker. If the work has no item yet, file it first (`ddflow task add <id> --title ... --globs ...`, MCP `ddflow_task action=add`), with globs that do not overlap work in flight.
- Pick the worker harness and model with the operator if they did not say; never pick a model the operator has not named or configured.
{% if scope %}- The operator named `{{ scope }}`: its first word may be an item id or a worker harness; the rest is guidance for the worker's brief.
{% endif %}

## 2. Ask ddflow for the plan (starts nothing)

    ddflow spawn --plan --worker <harness> --model <model> --item <id> --master auto

MCP: `ddflow_spawn plan=true worker model item master=auto` (in a lean tool list it is `ddflow_admin action=spawn`). The plan names the route, first usable wins (`[spawn].route_order`):

| `plan.route` | what it means | what you do |
|---|---|---|
| `run` | `[spawn].enabled` is on and a person approved a lane template for this worker | the plan's `run.call`: `ddflow spawn --run --template <T> --item <id>` (MCP `ddflow_spawn run=true template item`). ddflow claims the item for the lane, gives it a private home with only the ddflow MCP server, runs it in its own worktree, enforces the budget and watches it |
| `native` | the worker is your own harness and has a built-in subagent call | make the `instruct.native_call` from your session, with the brief the plan gives |
| `process` | the worker's headless argv is known | run `agent_action.argv` in `agent_action.cwd` (the item's worktree, after the printed `claim`) with the plan's `run_with`, in the background |
| `manual` | nothing above is usable | hand `instruct.manual_brief` to the operator for a session of its own |

A `refused` plan lists each refusal with its exact `next` call: run that call (or ask the operator when it is theirs), then plan again. Never edit the argv the plan returns.

## 3. Show the operator before anything starts

Say, in a few lines: the worker (harness, model, route), the item and its globs, the brief the worker gets (`plan.brief`), the caps in force (`plan.caps`: children, depth, budget), the permission profile (`plan.permissions`), and anything in `plan.unverified`. Start only on their yes. Turning on `[spawn].enabled`, writing a lane template and `ddflow lanes approve` are the operator's acts, never yours.

## 4. Start it, then watch without blocking

- `run`: the call returns at once with the lane id. Watch with `ddflow spawn status <lane>` (MCP `ddflow_spawn verb=status lane`): `starting` -> `running` -> `ended` (or `failed`), the lane's recent events, and one `lane.ended` record with its class (`ok`, `no_result`, `budget_stopped`, `operator_stopped`, `transient`, `crash`, ...).
- `process`: you started it; its exit code and stdout are the result. Record it with the plan's `record` call (it is stored as `agent_reported`, never as verified).
- `native`: the call returns when the subagent ends. A native call that **blocks** your session for the child's whole run (Kilo's and opencode's `task` tool) is for short work only. For longer work the plan must offer `run` or `process` instead: ask the operator to approve a lane template for the worker (then `run` comes first), or to put `process` before `native` in `[spawn].route_order` (`ddflow config spawn.route_order '["process", "native", "manual"]' --local`); then plan again and use the `run.call` or `agent_action` it returns.
- Check back between your own steps; do not sit in a loop or in `ddflow wait` for a worker. Every wait is bounded.

## 5. Stop, finish, report

- To stop a supervised lane: `ddflow spawn stop <lane>` (interrupt, then a stop after `lanes.stop_grace_s`). A process you started: stop it by its pid. Never kill by name.
- When it ends, read what it left: `ddflow show <id>` (gates, lease), `ddflow report <id> --brief`, the branch `ddflow/<id>`. The worker merges and completes its own item through the gates; you do not complete it for it.
- After you confirm the worker has exited and its item is finished, run `ddflow cleanup --item <id> --apply` from the coordinator's checkout before reusing the lane.
- Tell the operator in one short block: worker, item, how it ended, gates, what is left.

## Never

- start a worker the plan did not offer, or with flags the plan did not print;
- pass a force flag, approve a template, or turn on `[spawn].enabled` yourself;
- give the worker a key value: routes name the key variable only;
- let a worker spawn another (`[spawn].max_depth`) or exceed `[spawn].max_children`.
