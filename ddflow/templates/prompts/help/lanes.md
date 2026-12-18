# Lanes: who is working, and what to do next

A **lane** is an agent identity working this project. The ledger is read from the event log
alone, so there is nothing to register and nothing that can drift; it never starts, stops or
resumes an agent and runs no daemon. Acting on a lane (starting or resuming it) is a different command, still to come.

    ddflow lanes                 each lane: harness, model, item, last heartbeat, state, how long
    ddflow lanes --all           every lane: the gone ones (no event or heartbeat for lanes.ghost_after_s) too, and
                                 past the [output].max_rows row cap (the cap stays when
                                 [output].allow_full is false)
    ddflow lanes --watch         the same, redrawn when the log changes (or every watch_interval_s)
    ddflow lanes brief <lane>    that lane's whole first prompt: objective, assignment, lease and
                                 worktree, previous run (every agent-written text fenced as data)
    ddflow lanes advise          concrete moves, most urgent first, with the line to run
    ddflow lanes fleet           every agent the log has seen, past the lane window: role, harness,
                                 model, items, lease, stop reason; lost and live work first
    ddflow lanes resume <lane>   how to resume a stopped lane, or who took its item over; read-only
    ddflow lanes directive <lane> --item ID --text-file F
                                 record the prompt a lane was launched with (redacted, cut at
                                 [handoff_pack].max_directive_bytes), so `ddflow handoff` RESUME can
                                 print it, with the item, worktree and branch, after a restart; with none recorded, `handoff` RESUME
                                 and `lanes brief` read the harness subagent transcript (see [handoff_pack] transcript_*)
    ddflow lanes log <lane>      what a launched lane was told and said (its redacted io log): the assignment and
                                 the newest frames within a token budget; --kind, --text, --since, --check
    ddflow lanes pty <lane>      a lane held by a pty supervisor (outlives its control agent): state, --attach,
                                 --text, --kind stop|redraw, --cmd to start; see `ddflow help lane-pty`
    ddflow work path [name]      print (and create) a durable work directory under .ddflow/local/work/
                                 (default: your lane); `ddflow work list` shows each with size and cap ([work])
    ddflow handoff               the handoff pack for a fresh lead session: queue, fleet, what to resume
                                 (with the command), pending asks, schedules, directives, reports,
                                 preferences, machine profile, risks; fenced as data; see [handoff_pack]
    ddflow lanes --coordinator   the coordinator's screen: running suites, lease holders (idle ones
                                 flagged after lanes.idle_s), pending approvals with their commands,
                                 ready work per phase and, with `--item ID`, that item's blocked-by
                                 chain; each section is cut at lanes.coordinator_max_rows
    ddflow lease                 the lease holders table alone (the same holders)
    ddflow lanes controllers     the control sessions on record (yours marked), with their lanes;
                                 `lanes retire` ends yours, `lanes handoff <id>` passes it on

States:

- `working` — it holds a lease and has beaten inside `lease.ttl_s` (`lanes.stale_after_s`).
- `stale` — it holds the lease but has not beaten for that long; the lease has not lapsed yet.
- `waiting-on-glob` / `waiting-on-dep` — idle, and what is open is held by another lane's
  globs (the holder is named) or by an unfinished dependency.
- `idle-with-ready-work` — holds nothing, was heard from (an event or a heartbeat) inside
  `lanes.idle_s`, and `ddflow next` has something to offer. A longer silence is plain `idle`.
- `gone` — holds nothing and has written no event or heartbeat for `lanes.ghost_after_s` (default 7200):
  history, not a lane. The default table leaves it out and its footer says how many
  (`N gone ... --all`); the table is also cut at `[output].max_rows` (working lanes first) with
  an `N more` footer. `--all` (MCP `ddflow_lanes all=true`) lists every lane (still cut at
  the cap when `[output].allow_full` is false). 0 turns ghosts off.
- `stopped (done)` / `stopped (session ended, item unfinished)` — its session ended.
- `stopped (reason unknown)` — the lease lapsed and no `session.ended` says why. Never
  guessed as context exhaustion or a crash: the log does not record those.

`advise` lists: a stopped lane with unfinished work (resume it with its brief), an item
blocked by a named lane's globs, lanes idle beside ready work, and more working lanes than
the parallelism limit. Over MCP it is `ddflow_lanes` with `view` = `state`, `brief` or
`advise`. Exit 2 means nothing to show. The `[lanes]` knobs tune the window, the ghost and stale
thresholds, the watch interval and the size of advice and briefs.

Prompt example: "show me every lane, ghosts too" is `ddflow lanes --all`; "treat a lane as gone
after one hour of silence" is `ddflow config lanes.ghost_after_s 3600` (or `ghost_after_s = 3600`
under `[lanes]` in any config layer).

## Launching a lane of any harness

A lane template (`.ddflow/local/lane-templates.toml`, approved by a person with
`ddflow lanes approve NAME`; over MCP `ddflow_lanes` with `view` = `approve`) may name any
harness whose descriptor has a `[headless]` launch template; opencode and kilo keep their own path.
Optional fields pick the permission profile, effort and turn cap:

    [template.claude-fix]
    harness = "claude"
    route = "my-route"
    family = "claude"
    budget_usd = 2.0
    autonomy = "readonly"      # a profile of the descriptor's [autonomy]; default [headless].autonomy
    max_turns = 40

A harness the launch cannot start is refused with the call that fixes it (for example add
`[headless]` or `mcp_flag` to `.ddflow/harnesses.d/<id>.toml`). An agent with no MCP launch flag
that reads its servers from a config file in its own home (Hermes) is launched with `[mcp]`
`config_file`, `config_format`, `config_key` and `home_env`: the lane gets a private home holding
ddflow's one server entry, and the variable points the agent at it. Stream rules for its events live in
the directory `lanes.stream_rules_dir` (default `.ddflow/streams.d`, one `<harness>.toml` inside it). Example prompt: "approve the
claude-fix lane template and show me what it would run".

A lane authenticates through its template's route (the key by its env NAME, or a keyless LAN
endpoint), or, with `auth = "harness_login"` in the template (the route may then be empty), through
the harness's OWN login: the files listed in the operator-only `[lanes.auth]` table of the LOCAL
layer (`claude = ["~/.claude/.credentials.json"]`; a committed config cannot set it) are copied
READ-ONLY (0400) into the lane's private home and go with the lane; the real home is only read.
Each harness needs a person's consent to exactly its list: `ddflow lanes approve auth:claude`
(MCP: `ddflow_lanes view=approve lane=auth:claude`, refused for an agent); a changed list needs it
again, `ddflow lanes approve revoke-auth:claude` withdraws it, and `ddflow doctor` lists every
pass-through and its consent. Give such a template `price_in`/`price_out` so the budget stays
enforced. Example prompt: "let claude lanes use my Claude login: set the file list in the local
config, tell me the consent command, and show what doctor reports".

## Lane chains: what to put in one lane

Items that depend on each other, or that write the same files, run one after another in the
SAME lane; everything else runs in parallel lanes. `ddflow next --json` and `ddflow dispatch --json`
return that as `chains`: each chain is an ordered list of items (`C > B > A`) with, for every step,
why it follows (`needs:C`, `globs:src/a.py<>src/**`), the chains it must wait for (`after`),
what it waits on outside the chains (`waits_on`) and whether its head can start now (`startable`).
A dependent that is not ready yet is included after the item it waits on. Over MCP it is
`ddflow_view` with `action` = `dispatch`. Nothing is started or claimed: the chains are advice.

Four `[lanes]` knobs shape it, set in `.ddflow/config.toml`, by `ddflow config`, or over MCP by
`ddflow_configure` (`set` and `value`):

    chain_max_items = 6          a longer run is cut into consecutive chains (a later one is `after` the earlier)
    chain_max_est_tokens = 0     the lane's token budget; 0 is unset (no estimates exist yet), and an item
                                 with no estimate then counts as the whole budget: unknown is not unlimited
    chain_exclude_globs = []     globs that never join two items (a changelog, a hub module)
    chain_max_rows = 20          most chains returned (earliest first); `chains_total` counts them all

Example prompts: "cut the lane chains at 4 items" (`ddflow config lanes.chain_max_items 4`),
"stop docs/** from chaining items into one lane" (`ddflow config lanes.chain_exclude_globs
'["docs/**"]'`), "show me the lane chains" (`ddflow dispatch`).

## Release at enqueue and wake reasons

When only machine gates remain, holding a lease while the integrator waits for the suite
is hold-and-wait. Release at enqueue hands the item to the merge queue and frees the lane:

    ddflow queue add ITEM --release       MCP: ddflow_queue action=add id=ITEM release=true
    ddflow queue run                      the integrator: runs the machine gates left, merges, completes

The release ends the lease and the lane may `ddflow next`; the integrator runs under the
author identity recorded at release. Judgement gates (`lanes.release_gates`, default
rubber_duck, critic, bug_hunt, dedupe) must be passed on the CURRENT tree or the release
is refused (exit 3) with the reason; `lanes.release_machine_gates` (standards) plus ci and
unit_tests are the integrator's own. A red run PARKS the entry with a resume brief and
wakes the lane. `[lanes].release_mode` is `off` (never), `flag` (`--release` only) or
`auto` (every eligible enqueue); `release_max` caps how many wait. The full reference is
`docs/ddflow/lane-consolidation.md`.

A wait wakes with a **reason** delivered through the lane inbox (one file per message,
fenced as untrusted data): `ready`, `merge_offer`, `yield`, `message`; the most urgent
(yield, then merge_offer, then ready, then message) is the wake reason. `ddflow wait`,
`watch` and `heartbeat` all deliver through the one inbox door.

## Role packs

`ddflow brief --role phase-closer|fixer|researcher|reviewer [--phase ID | --item ID]` prints the
project's standing rules for that role (tests first, ratchet offenders by name, the detached
suite recipe with the maximum timeout, the approvals relay protocol, one pins recipe per
approval, the docs-wave stop, no push), so a coordinator sends one line instead of retyping
them. The packs are `[roles]` config (`phase_closer_rules` and the like, one line each; a line
`rule:<id>` is rendered from that rule record), overridable in any config layer and cut at
`[roles].budget_tokens`. An unknown role refuses and lists the roles. `brief --for-agent NAME
ITEM --role R` appends the pack to the launch brief; over MCP it is `ddflow_brief` with `role`.

For an ordered assignment, run `ddflow lanes assign <lane> --items T1,T2 --handle <native-id>`
or `ddflow session assign` with the same arguments. Over MCP, call `ddflow_session` with
`action=assign`, `lane`, ordered item IDs in `text`, and optional `handle`.
`ddflow lanes --json` shows the chain and its cursor. Ask to turn off the lane chain ledger,
or set `lanes.chain_ledger` to false through the normal configuration surfaces.

Use `ddflow next --lane <lane>` to see its ready successor and chain position. Release and
continuation messages use the same recorded order. Say “use the normal queue order again”
or run `ddflow config lanes.chain_sticky false` to turn off the preference.
