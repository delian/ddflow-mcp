# Dispatch hint (DX-dispatch-nudge)

A master session only learns that slots are free when the operator says so. With the hint on,
the SessionStart and UserPromptSubmit hooks `ddflow hooks install` writes show the session one
short line from `ddflow dispatch`:

    2 slots free; start: DX-a, DX-b (+1 more)

It starts nothing: the session spawns the agents with its own tools. It speaks only when a
slot is free AND an item is ready AND the line changed since it was last shown (a fingerprint in
`.ddflow/local/dispatch-nudge.json`); a changed line waits out the cool-down; the same line is
never repeated. It names at most as many ids as there are free slots, the plan has already
applied the parallelism cap and the reserved slots, and a failure inside it is swallowed. If the
fingerprint cannot be saved (a read-only `.ddflow/local`) the hint is not shown: a line that cannot
be remembered would repeat at every prompt.

Stop and SubagentStop hooks cannot show the model anything in Claude Code (they are not in the
harness's `[hooks].inject`), so no hint rides them: the next prompt or session start carries it.

Four ways to set it (default off):

- file: `[dispatch] nudge = true` in `.ddflow/config.toml` (project) or `.ddflow/local/config.toml`
  (machine); `nudge_cooldown_s` (1200), `nudge_max_chars` (400), `nudge_max_items` (5).
- CLI: `ddflow config --set dispatch.nudge=true`.
- MCP: `ddflow_config` action `set`, key `dispatch.nudge`, value `true`.
- prompt: "turn the dispatch hint on for this project" -- the agent runs the CLI or MCP form.
