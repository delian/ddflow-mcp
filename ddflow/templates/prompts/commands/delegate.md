Use this workflow by default for every genuine implementation request in a **control session**, unless the operator explicitly asked for inline work. Create or select its ddflow item, delegate it, and keep the control session responsive. Greetings, status requests, coordination and read-only explanations create no item, claim or worker; answer them directly.

Delegate {% if scope %}`{{ scope }}`{% else %}the work the operator names{% endif %} to another coding agent through ddflow, and keep track of it until its result is back.

You are the **controller**. ddflow plans and, where allowed, starts and supervises the worker; you never improvise a launch command or implement the item inline. Whatever harness you run in (Claude Code, Kilo, opencode, Hermes, Codex, ...), the steps are the same: the plan is computed for YOUR harness and the worker's, so read it rather than assuming.

A managed worker given an item implements that item itself. It never delegates onward or starts a child worker; the depth and child caps are backstops, not permission to recurse.

## 1. Pin down what is delegated

- One ddflow item per worker. If the work has no item yet, triage and file it first (`ddflow task add <id> --title ... --needs ... --globs ...`, MCP `ddflow_task action=add`), in the right phase, with dependencies, tags and non-overlapping write globs.
- If a selected or paused item reports drift, apply **Reconcile drift before work** in the
  shared driver. Preserve the worktree and coordinate with its live owner through a bounded
  wait and a named follow-up. When a worker takes the item, have it sync the recorded base
  and check upstream evidence before editing. Verify a full existing landing before retiring
  a duplicate.
- Pick the worker harness and model with the operator if they did not say; never pick a model the operator has not named or configured. The planned worktree, claim, gates, telemetry and recovery belong to that item, not to your control session.
{% if scope %}- The operator named `{{ scope }}`: its first word may be an item id or a worker harness; the rest is guidance for the worker's brief.
{% endif %}

## 2. Ask ddflow for the plan (starts nothing)

    ddflow spawn --plan --worker <harness> --model <model> --item <id> --master auto

Over MCP use `ddflow_spawn plan=true worker model item master=auto` (the family tool is `ddflow_admin action=spawn`).

For Codex-to-Codex work, look for `collaboration.spawn_agent` with `message` and `task_name` in your current tool list. When exposed, tell the planner which native tool you can call.

    ddflow spawn --plan --worker codex --model <model> --item <id> --master codex --native-tool collaboration.spawn_agent

Over MCP use `ddflow_spawn plan=true worker=codex model=<model> item=<id> master=codex native_tool=collaboration.spawn_agent` (or the same arguments to `ddflow_admin action=spawn`). Use the selected native call for Codex-to-Codex work. If the tool contract is unavailable or the plan selects a different route, report the blocked Codex-to-Codex launch. Use a host login or API route only for a cross-harness launch the operator has explicitly approved.

Read the selected route in the plan. The planner applies `[spawn].route_order` and the recorded capabilities.

| `plan.route` | what it means | what you do |
|---|---|---|
| `run` | `[spawn].enabled` is on and a person approved a lane template for this worker | the plan's `run.call`: `ddflow spawn --run --template <T> --item <id>` (MCP `ddflow_spawn run=true template item`). ddflow claims the item for the lane, gives it a private home with only the ddflow MCP server, runs it in its own worktree, enforces the budget and watches it |
| `native` | the worker is your own harness and the planner verified a known nonblocking subagent call that runs in the background by design or through its recorded argument | make the `instruct.native_call` from your session, with the brief the plan gives |
| `process` | the worker's headless argv is known | run `agent_action.argv` in `agent_action.cwd` (the item's worktree, after the printed `claim`) with the plan's `run_with`; `agent_action.background` is true |
| `manual` | nothing above is usable | hand `instruct.manual_brief` to the operator for a session of its own |

Only `run` is the full ddflow-managed mode, and only after its configured template and permissions are approved. Follow the plan's native route or an approved detached `process` fallback where the launch rules above allow it; when those are unavailable, take the `manual` fallback or report the refusal `unavailable`. Blocking or unknown native behavior is never a reason to implement inline or guess a launcher.

Capabilities come from the worker's harness descriptor and the plan, never from a harness's name or a generic subagent assumption. Unsupported compaction, token/turn control, resume or launcher behavior stays `unverified` or `unavailable`: do not invent flags or claim a cap that the selected route cannot enforce.

A `refused` plan lists each refusal with its exact `next` call: run that call (or ask the operator when it is theirs), then plan again. Never edit the argv the plan returns.

## 3. Show the operator before anything starts

Say, in a few lines: the worker (harness, model, route), the item and its globs, the brief the worker gets (`plan.brief`), the caps in force (`plan.caps`: children, depth, budget), the permission profile (`plan.permissions`), and anything in `plan.unverified`. Start only on their yes. Turning on `[spawn].enabled`, writing a lane template and `ddflow lanes approve` are the operator's acts, never yours.

## 4. Start it, then watch without blocking

Run `ddflow brief` before starting the lane to initialize this controller's change cursor. If automatic change injection is off, run `ddflow changes` to initialize it. For a native launch, record the returned handle and the worker's ddflow identity with `ddflow lanes directive <lane> --item <id> --agent-id <handle> --text-file <brief>`.

- `run`: the call returns at once with the lane id. Watch with `ddflow spawn status <lane>` (MCP `ddflow_spawn verb=status lane`): `starting` -> `running` -> `ended` (or `failed`), the lane's recent events, and one `lane.ended` record with its class (`ok`, `no_result`, `budget_stopped`, `operator_stopped`, `transient`, `crash`, ...).
- `process`: you started it; its exit code and stdout are the result. Record it with the plan's `record` call (it is stored as `agent_reported`, never as verified).
- `native`: make the plan's exact call and keep the returned handle for status and coordination while the worker runs. Treat unknown or blocking calls as unavailable for implementation and follow the approved fallback rules above.
- Check back between your own steps; do not sit in a loop or in `ddflow wait` for a worker. Every wait is bounded.

Relay lane milestones to the operator in the control chat as they arrive. Use one short update for the start, each item handoff, each approval or blocker, the merge and item close, and the lane's terminal exit. Batch routine progress. Use the lane, item and milestone IDs to avoid repeating a report from a hook, receipt or native result. Report a terminal exit and item completion separately, and use `ddflow show` or `ddflow report` to verify the item state.

Give the worker this controller's verified session address when the mailbox supports it. For a milestone outside the lifecycle feed, the worker uses `ddflow session message --to session:<controller> --item <id> --key <stable-milestone-id> --text <short-report>`. Use `ddflow session inbox` to find a verified sender address if `--as-address` is needed. Request `--live` only when the configured notification route supports it. Acknowledge the receipt after relay with `ddflow session ack <receipt>`. A queued receipt waits for pickup. On a harness without live delivery, read and relay worker reports on the next operator interaction through the hook, MCP note, `ddflow brief`, or `ddflow session inbox`. Keep transcripts, reviewer logs and heartbeat messages out of the update.

## 5. Stop, finish, report

- To stop a supervised lane: `ddflow spawn stop <lane>` (interrupt, then a stop after `lanes.stop_grace_s`). A process you started: stop it by its pid. Never kill by name.
- When it ends, read what it left: `ddflow show <id>` (gates, lease), `ddflow report <id> --brief`, the branch `ddflow/<id>`. The worker merges and completes its own item through the gates; you do not complete it for it.
- After you confirm the worker has exited and its item is finished, run `ddflow cleanup --item <id> --apply` from the coordinator's checkout before reusing the lane.
- Relay the terminal report once in the control chat. Name the worker, the item, how the lane ended, and any gate or follow-up still open.

## Never

- start a worker the plan did not offer, or with flags the plan did not print;
- pass a force flag, approve a template, or turn on `[spawn].enabled` yourself;
- give the worker a key value: routes name the key variable only;
- let a worker delegate or spawn another, exceed `[spawn].max_children`, or mistake `[spawn].max_depth` for permission to recurse.
