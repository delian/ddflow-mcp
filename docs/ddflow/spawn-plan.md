# Spawn plan (XA-spawn-plan)

`ddflow spawn --plan` answers "how do I start worker W, with this model, effort, permissions and
budget?" with a **plan**. It starts nothing and claims nothing; `--run` (below) starts one, and the
plan's `run` field says whether that call is available and why not.

    ddflow spawn --plan --worker kilo --model provider/model --item X1
    ddflow spawn --plan --worker claude --model sonnet --effort low --budget-usd 2 --permissions plan
    ddflow spawn --plan --worker claude --master claude --model sonnet   # same harness: a native call
    ddflow spawn --plan --worker codex --master codex --native-tool collaboration.spawn_agent --model gpt-6.2-sol --item X1
    ddflow spawn --plan --worker kilo --route lan-vllm --model m --remote  # a remote server: instruct only

The parameters are the worker spec: `--worker` (harness id), `--master` (the caller's harness,
`person`, or `auto` to read the environment), `--model`, `--route` (a model-catalog provider
route), `--effort`, `--permissions` (a profile of the worker's harness), `--budget-usd`, `--item`,
`--worktree new|adopt|none`, `--task` (text added to the item's brief), `--depth` (the caller's
own spawn depth) and `--remote` (ddflow runs where it cannot reach your shell or files).

For a session that exposes `collaboration.spawn_agent` with `message` and `task_name`, use
`--native-tool collaboration.spawn_agent` (`native_tool` in MCP). This identifies the active
Codex tool contract. The call returns a handle while the worker runs, so the plan provides no
background flag. The native worker claims the item itself and works in the returned worktree.
A Codex harness name or local executable version alone leaves its native tool contract unknown.
A separate credential-backed launch requires the operator's permission.

## One call: plan and act (P-spawn.engine)

`ddflow spawn --worker W --item I [--task T] [--model M ...]` (no `--plan`, no `--run`) plans the
worker and ACTS on the plan's route: the supervised `run` route is started at once (the same
`spawn --run` with the plan's template and item: claim, worktree, detached supervisor) and the lane
id comes back with the plan; any other route (native, process, manual) returns the plan's exact
instruction for the caller to carry out, saying nothing was started (ddflow starts only a
supervised lane by itself); a refused plan is refused with each next call. The reply's `engine`
says which (`start`, `instruct`, `refuse`) and why. `--blocking` starts the lane and then waits for
it like `spawn wait` (bounded by `spawn.wait_timeout_s`, exit 2 on timeout); it is refused unless
`spawn.allow_blocking` is true, since a master that blocks holds its own session. The lane's
registry entry records the master as its parent. Over MCP: `ddflow_admin action=spawn worker=W
item=I` (`blocking=true timeout=N`). Prompt: "get kilo to do X1" -> `ddflow spawn --worker kilo
--item X1`.

## What the plan says

- `route`: `run` (the supervised `ddflow spawn --run --template T --item I`: private home, MCP door,
  worktree, budget stop), `native` (the caller's own harness starts a subagent with its built-in call
  and the plan prints the arguments), `process` (an argv run as a separate process) or `manual` (a
  printed brief for a harness whose facts nobody read). The order tried is `spawn.route_order`;
  a usable native route first in that order takes precedence over a supervised run. Otherwise
  `run` is tried first wherever `process` is allowed. It is usable when `spawn.enabled` is on, the
  kill file is absent, a person approved a lane template for the worker and an `--item` is named;
  the template names the model and budget, so a run needs no `--model`; a `--model` or `--route`
  picks the approved template that names exactly it (none: the `process` route), and an explicit
  `--budget-usd`, `--effort`, `--permissions` or `--task` keeps the `process` route. A catalog
  `--route` with an address of its own never takes the `process` route: ddflow writes that address
  only into a supervised lane's config, so the plan is `run`, or `manual` with a note. Each template is judged by the refusals `--run`
  itself applies (route, key NAME, endpoint slots, caps); the call carries the caller's `--depth`.
  With a remote server the lane runs on that host, in its own worktree there (the `reason`
  says so). The caller reads `spawn status <lane>` at most once a minute until the lane is no
  longer live (`lanes.run_idle_s` and `lanes.run_wall_s` bound it).
- `run`: always present. `available` and the `reason` (the knob, the kill file, each template by
  name: not approved -> `ddflow lanes approve <T>`, unsound -> `ddflow lanes`), the approved
  `templates`, and the exact `call` (CLI argv, `ddflow_spawn` and `ddflow_admin action=spawn`
  arguments) once an item is named.
- `local` and `instruct` are always present: `local` says whether the worker could be run here
  (the `run` route, or `process` with the binary on this machine and the server not remote),
  `instruct` is the snippet for the caller (`spawn_run`, `process_argv`, `native_call` or
  `manual_brief`).
- `mode`: `run` for the `run` route (make the `spawn_run` call; the lane claims the item and its
  supervisor records the end); `spawn` when it could be run here (a person at a local shell, the worker's binary
  present: `launch` holds the exact spec); `instruct` when the caller is itself an agent or ddflow
  runs remotely: `agent_action` holds the exact `argv`, `cwd`, expected outcome and the
  `record` call to make afterwards. The result is stored as `agent_reported`, never as
  server-verified.
- `refused`: each entry has a `code`, the reason and the exact `next` call (a hidden model, a cap, a
  permissions profile the worker lacks, a budget nothing enforces, an unset key NAME).
- `unverified`: facts nobody read. They are listed, never filled in.
- `caps`: children, depth and budget in force; `identity`: the `DDFLOW_AGENT` the worker acts as;
  `claim`: for a `process` route the claim the CALLER makes first, for the worker's identity; the
  argv's `cwd` is the worktree that claim creates (the main checkout only without an item or with
  `--worktree none`); `agent_action.on_launch_failure` is the release to make when the process
  never starts. A `{prompt_file}` argv (hermes `--query-file`) reads the brief from a file:
  `agent_action.files` names it, written under `.ddflow/local/spawn/briefs/` by the plan when the server runs
  on the caller's machine, else a path relative to the `cwd` the caller writes first. An argv
  placeholder only a supervised lane renders (`{mcp_config}`, `{session}`) makes the `process`
  route unusable and names the `spawn --run` call instead.

Over MCP it is the `spawn` action of `ddflow_admin` (the existing admin family, no tool of its own
in the lean list), for example
`ddflow_admin action=spawn plan=true worker=kilo model=provider/model item=X1`.

## Asking by prompt

- "Run X1 on kilo with model provider/model" -> `ddflow spawn --plan --worker kilo --model
  provider/model --item X1`, then run the `agent_action` argv in the background and record the
  result with the `record` call.
- "Run X1 on claude with sonnet, a 2 USD cap" -> `... --worker claude --model sonnet --budget-usd 2`
  (claude has a budget flag; a harness without one is refused unless `spawn.require_budget_cap` is
  false).
- "Make it cheaper and quieter" -> add `--effort low`.

## Running a worker (XA-spawn-run)

`ddflow spawn --run --template T --item I` starts ONE worker from a lane template a person approved at
its digest (`ddflow lanes approve T`), detached from you: it returns in about a second with the lane
id, the supervisor's pid, the log path, the worktree and the lease holder, and the worker keeps
running when your shell, session or MCP server ends. It claims the item for the lane's own identity
first. `ddflow spawn status <lane>` reads the lane's state, its pids and its latest events.

    ddflow spawn --run --template cheap-impl --item X1
    ddflow spawn status cheap-impl-20261116T054311Z-1f1c35a5

It refuses, starting and claiming nothing, when `spawn.enabled` is false (the default), the kill file
`.ddflow/local/spawn.off` exists, the template is not approved at its digest, the item is unknown or
not claimable, a cap is hit (`spawn.max_children` per master, `spawn.max_depth`: a worker never spawns,
`spawn.max_total_budget_usd` over the live workers, the route's endpoint slots) or a key variable NAME
the route needs is unset (the name is printed, never a value). Over MCP: `ddflow_admin action=spawn
run=true template=T item=I`, and `action=spawn verb=status lane=L`. Prompt: "start template cheap-impl
on X1 and tell me when it is done" -> `ddflow spawn --run ...`, then poll `spawn status`.

The supervisor feeds the lane's `usage` events to the runtime budget stop (the template's `budget_usd`)
and writes the lane's one `lane.ended` event when it ends. The kill switch is the knob `spawn.enabled`
plus the file named by `spawn.kill_file`; both stop NEW runs. Stopping a running lane is `spawn stop`.

## Stopping a worker (XA-spawn-stop)

`ddflow spawn stop <lane>` ends one running lane the way the Lane contract says: the supervisor
INTERRUPTS the agent first (an adapter without the capability is stopped at once), and when the agent is
still running `lanes.stop_grace_s` seconds later it STOPS it (SIGTERM to the agent's process group, SIGKILL
after the grace). The verb itself returns at once ("stopping"); read the end with `spawn status <lane>`.
The lane's one `lane.ended` event carries class `operator_stopped`, so `ddflow lanes brief <lane>` says
an operator stopped it.

    ddflow spawn stop cheap-impl-20261116T054311Z-1f1c35a5

A stop asked while the supervisor is still starting is QUEUED: a marker file `.ddflow/local/lanes/<lane>.stop` that the supervisor reads once its signal handler is in place, so a `run` followed at once by a `stop` is not lost.

Only what ddflow itself started is ever signalled: the one pid is the supervisor the registry
(`.ddflow/local/lanes/<lane>.json`) names, re-proven by its kernel start time just before the signal. An
unknown lane, an ended lane, a lane whose supervisor is gone while its agent still runs or whose pid has been reused by another
process and a lane with no recorded start time are REFUSED (exit 3) with the next call, and nothing is
signalled: no process is found by a name or pattern, and nothing else is ever killed. The one knob is
the existing `lanes.stop_grace_s` (`ddflow config lanes.stop_grace_s 30`, 0 stops at once); there is no new
knob. Over MCP: `ddflow_admin action=spawn verb=stop lane=L` (no tool of its own).
Prompt: "stop lane cheap-impl-2026... and tell me when it has ended" -> `ddflow spawn stop <lane>`, then
poll `spawn status <lane>` until its state is `ended`.

A lane whose processes are gone is SETTLED instead, signalling nothing: either its supervisor and
agent both died, or no supervisor was ever recorded (the start crashed) and the start grace has passed
and its supervisor job no longer runs. `stop` writes the run's `lane.ended` (class `launch_failed` for a
run that never started, which also frees the claim and is not counted against `spawn.max_resumes`), and
`spawn resume <lane>` (or, with no session, a fresh `spawn --run`) is the next call. A `resume` whose
claim is refused or raises puts the ended entry back as it was.

## Is the lane really guarded?

ddflow writes its guard (a hook, or a plugin for opencode and kilo) into the lane's home, but only the
client runs it. The guard's own command leaves a mark on every call. When a tool call that the guard had
to see goes by in the lane's stream and no mark is there `lanes.guard_grace_s` seconds later (default 60;
raise it on a host that starts processes slowly), the guard did not run:

- a lane with `full_access` is stopped (end class `unguarded`), since it may not start without a guard;
- any other lane goes on, still checked at commit, and `spawn status` shows `guard not loaded`, the list
  `NOT GUARDED`; whoever started it gets a message.

The mark is a file made at the launch; the guard only dates it, so a full disk does not prevent it. When
the file is gone or cannot be changed (a read-only home), or the launch's record of the guard is lost,
that is shown as `guard not proven`, never as a guard that did not run. A lane with `full_access` is
stopped for it all the same.

A run that ends by itself with exit 0 before that time is judged at its end; one that crashed or was
stopped so early is not, since the check may have been cut off.

A lane whose client has no blocking hook at all (`detect`) was never called guarded and is not judged.

## Results back to the master (AA-spawn-result)

`ddflow spawn status <lane> --result` adds the lane's `result`; `ddflow spawn wait <lane> [--timeout S]`
reads the lane every `spawn.wait_poll_s` until it is over, or until the timeout (capped by
`spawn.wait_timeout_s`), and returns the same result with `timed_out` and the call that waits again
(`poll`) and exit 2; it never blocks past the cap, and a non-finite `--timeout` is refused. The result: `state`, `over`, the end `class`, `exit_code` and
`exit_meaning` from the lane's `lane.ended` record, `final_message` (the newest settled text, at most
`spawn.result_chars` characters, cut and counted; `unavailable` or `possibly stale` when the events
file was not read whole or events were dropped), `usage` (tokens, `cost_usd` and `cost_basis`:
`stream` or `unavailable`, never 0), `worktree`, `branch`, `base`, `ahead` (commits on the branch
past the base, -1 when unreadable) and the item's `gates` by outcome. The final message is the
worker's text, so it comes FENCED as data (`<ddflow-record kind="handback" trust="agent">`): an
"approved" sentence inside it is a quote, never an approval. Its hazard scan is SE-hazard-scan's
engine; until it ships, `scan` says `unavailable`. Over MCP: `ddflow_admin action=spawn verb=wait
lane=L timeout=60` or `verb=status lane=L result=true`. Prompt: "wait for lane L and show me what it
did" -> `ddflow spawn wait L`.

## Resuming a lane (P-agent-parity.launcher)

`ddflow spawn resume <lane> [--task T]` re-invokes an ENDED lane's agent session: the session id its
stream reported (in the lane's `lane.ended` record) through the descriptor's `[headless].resume_flag`,
under the same lane identity, worktree and lease, by the same supervisor (budget stop, watchdog, one
new `lane.ended`). The session gets `--task` (or a default continuation), not the item's whole brief
again. It is refused, starting nothing, while the lane is live (wait or stop it first), when its
stream reported no session id, when the harness has no resume flag, when the worktree is gone, past
`spawn.max_resumes` resumes of that lane, and by every `--run` refusal (kill file, `spawn.enabled`,
template approval at its digest, caps, key NAME, endpoint slots). Over MCP: `ddflow_admin
action=spawn verb=resume lane=L task=...`. Prompt: "pick lane L up again and have it add the test" ->
`ddflow spawn resume L --task "add the test"`, then `ddflow spawn wait L`.

Ports and adapters: resume reuses the lane registry (state, compare-and-swap `update_if_current`),
the event log (`lane.ended`), the claim/lease verbs, the clock and the one detached job launcher; it
adds no port and no adapter. The judgement (`services/spawn/resume.py`) is a pure service function;
the effects stay in `api/spawn_run.py`. A resume stays on the harness the lane started on (a lane that predates that record is refused: start a fresh run).

## Being told when a lane ends (P-spawn.notify)

A master need not poll: the supervisor's one `lane.ended` event (written while `lanes.end_record` is
on, the default; off, the master reads `spawn status` itself) is a BINDING change in the change feed
(`lane <id> finished|failed|stalled|interrupted|ended`, with the item, the end class and the exit
meaning, and the call that reads the result). The doors that already deliver binding changes hand it to the lane's
MASTER only (the master the lane's registry entry names: the agent that ran `spawn --run`, on this
machine; a master that is gone hears nothing, and the end stays readable with `spawn status` and
`ddflow changes`), once: the hook
push at the master's next tool call where its harness has a hook, the note on its next MCP reply,
and its brief's "Changed since you last looked". It is fenced as data and bounded by `[changes]`
like every other change (`changes.enabled`, `changes.min_interval_s`, `changes.hook_max_tokens`).
`ddflow spawn wait <lane>` stays for a master that wants to block. `ddflow changes` lists the lane
entries too.

## Bounded lane files (XA-spawn-prune)

Each spawned lane leaves `.ddflow/local/lanes/<lane>.json`, its `.log`, its `.events.jsonl` and its
private home; each `{prompt_file}` plan leaves a brief under `.ddflow/local/spawn/briefs/`. At every
`spawn --run`, all but the newest `spawn.keep_ended` ended lanes lose those files (oldest end first);
a live lane is never touched, and a lane whose files cannot all be removed keeps its entry until a
later run removes them. A brief is an input a planned worker may not have read yet, so it is bounded
by age, not by count: each plan that writes a brief first removes the briefs last written more than
`spawn.brief_max_age_s` ago (7 days by default, 0 removes none; planning the same brief again restarts its age), on
every route, also when nothing is ever run (a remote caller's copy on its own machine is its own
to remove). The committed record of a run, its `lane.ended` event,
stays. A lane's agent identity writes its own committed event shard (`.ddflow/events/<lane>.jsonl`,
a few events per run): accepted and measured here, not pruned (it is the log). `ddflow spawn status`
with no lane lists the known lanes, newest first, each in the state `spawn status <lane>` reports
(at most `spawn.list_rows`, with a count of the rest).

## Knobs

`[spawn]`: `enabled`, `max_total_budget_usd`, `kill_file`, `event_log_bytes`, `route_order`, `max_children`, `max_depth`, `default_profile`, `require_model`,
`require_budget_cap`, `where`, `brief_chars`, `result_chars`, `wait_timeout_s`, `wait_poll_s`, `keep_ended`, `brief_max_age_s`, `list_rows`, `allow_blocking` and `max_resumes`. Set them in the config file at any layer, with
`ddflow config spawn.<knob> <value>`, or over MCP with `ddflow_configure`. A harness descriptor's `[headless]` section is the source of its argv and flags (it wins);
`templates/spawn_facts.toml` tops up what a descriptor has no field for (budget flag, cwd flag, native
call) and answers alone for a harness whose descriptor has no `[headless]`.

## Code map

`ddflow/services/spawn/plan.py` is the pure planner (it starts nothing), `facts.py` reads a harness's
descriptor `[headless]` section first and `ddflow/templates/spawn_facts.toml` (each fact with the
source and tool version it was read from) second, `render.py` is the text form,
`ddflow/api/spawn.py` resolves the caller, the machine and the item, and
`ddflow/services/spawn/run.py` is the pure set of `--run` refusals, `ddflow/services/spawn/stop.py` the pure judgement of `stop`, `ddflow/api/spawn_run.py` starts the lane and reads `status`, `ddflow/api/spawn_supervise.py` is the detached supervisor process, `ddflow/services/lanes/registry.py` the per-lane registry file under `.ddflow/local/lanes/`, and
`ddflow/surfaces/declared/spawn.py` is the one declaration of the CLI command and the
`ddflow_admin action=spawn` entry. A harness in neither facts source is planned as a printed brief,
never guessed. The row in `docs/ddflow/lane-driver.md` follows when that file is free.
