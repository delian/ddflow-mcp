# Spawn plan (XA-spawn-plan)

`ddflow spawn --plan` answers "how do I start worker W, with this model, effort, permissions and
budget?" with a **plan**. It starts nothing, claims nothing and writes nothing; the verb that runs a
worker is a later item (XA-spawn-run), and the plan says so in its `run` field.

    ddflow spawn --plan --worker kilo --model provider/model --item X1
    ddflow spawn --plan --worker claude --model sonnet --effort low --budget-usd 2 --permissions plan
    ddflow spawn --plan --worker claude --master claude --model sonnet   # same harness: a native call
    ddflow spawn --plan --worker kilo --route lan-vllm --model m --remote  # a remote server: instruct only

The parameters are the worker spec: `--worker` (harness id), `--master` (the caller's harness,
`person`, or `auto` to read the environment), `--model`, `--route` (a model-catalog provider
route), `--effort`, `--permissions` (a profile of the worker's harness), `--budget-usd`, `--item`,
`--worktree new|adopt|none`, `--task` (text added to the item's brief), `--depth` (the caller's
own spawn depth) and `--remote` (ddflow runs where it cannot reach your shell or files).

## What the plan says

- `route`: `native` (the caller's own harness starts a subagent with its built-in call and ddflow
  prints the arguments), `process` (an argv run as a separate process) or `manual` (a printed brief
  for a harness whose facts nobody read). The order tried is `spawn.route_order`.
- `local` and `instruct` are always present: `local` says whether ddflow could run the worker here
  (true when the route is `process`, the binary is on this machine and the server is not remote; it
  does not mean an approved run command exists, which is XA-spawn-run), `instruct` is the snippet for the caller
  (`process_argv`, `native_call` or `manual_brief`).
- `mode`: `spawn` when ddflow could run it here (a person at a local shell, the worker's binary
  present: `launch` holds the exact spec); `instruct` when the caller is itself an agent or ddflow
  runs remotely: `agent_action` holds the exact `argv`, `cwd`, expected outcome and the
  `record` call to make afterwards. The result is stored as `agent_reported`, never as
  server-verified.
- `refused`: each entry has a `code`, the reason and the exact `next` call (a hidden model, a cap, a
  permissions profile the worker lacks, a budget nothing enforces, an unset key NAME).
- `unverified`: facts nobody read. They are listed, never filled in.
- `caps`: children, depth and budget in force; `identity`: the `DDFLOW_AGENT` the worker acts as;
  `claim`: the claim the worker's brief tells it to run first.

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

## Knobs

`[spawn]`: `route_order`, `max_children`, `max_depth`, `default_profile`, `require_model`,
`require_budget_cap`, `where` and `brief_chars`. Set them in the config file at any layer, with
`ddflow config spawn.<knob> <value>`, or over MCP with `ddflow_configure`. A harness descriptor's `[headless]` section is the source of its argv and flags (it wins);
`templates/spawn_facts.toml` tops up what a descriptor has no field for (budget flag, cwd flag, native
call) and answers alone for a harness whose descriptor has no `[headless]`.

## Code map

`ddflow/services/spawn/plan.py` is the pure planner (it starts nothing), `facts.py` reads a harness's
descriptor `[headless]` section first and `ddflow/templates/spawn_facts.toml` (each fact with the
source and tool version it was read from) second, `render.py` is the text form,
`ddflow/api/spawn.py` resolves the caller, the machine and the item, and
`ddflow/surfaces/declared/spawn.py` is the one declaration of the CLI command and the
`ddflow_admin action=spawn` entry. A harness in neither facts source is planned as a printed brief,
never guessed. The row in `docs/ddflow/lane-driver.md` follows when that file is free.
