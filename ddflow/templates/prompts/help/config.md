# Configuration

    ddflow config --explain               every knob, its value, where it came from
    ddflow config --explain --filter lease   just one section
    ddflow config --append-toml '...'     add config without a shell editor
    ddflow config defaults                the packaged default.toml, every default in one file

Resolution, lowest to highest: the packaged `default.toml` → `.ddflow/config.toml` →
`.ddflow/local/config.toml` → `DDFLOW_<SECTION>_<KNOB>` in the environment. Every knob
carries its documentation in place, and a test asserts it, so the reference cannot rot away
from the code.

`default.toml` ships with ddflow and is generated from the section declarations: never edit
it, and set a project's value in `.ddflow/config.toml` instead. Working on ddflow itself,
`ddflow config defaults --write` (or `ddflow pins regenerate --only default-toml`) rewrites
it after a knob or a default gate changed; the `default-toml` pin fails until you do. Over
MCP, `ddflow_configure` with no arguments lists the same values with their meaning. A
damaged or missing file warns and leaves the built-in defaults in effect; a stale one warns
and its values apply.

**An unknown section or knob is an ERROR, never a silent drop.** `[leases]` for `[lease]`
used to leave every knob at its default while the operator believed the file was in
effect — which is the silent-knob-drop class, in the module written to prevent it.

Gates, reviewers and companion servers live in their own tables and their own files:

    .ddflow/gates.toml       [gate.<name>]  command, cwd, mutations
    .ddflow/config.toml      [[reviewer]]   a model from a different family
    .ddflow/companions.toml  [[companion]]  MCP servers that serve the gates

## Prompts are configuration too

Every prompt this tool sends to a model, and every help page you are reading, is a
template on disk. `ddflow prompts list` shows where each resolves from;
`ddflow prompts eject <name>` copies the shipped default into `.ddflow/prompts/`,
where it takes precedence. Rewrite the workflow without touching code.

## Suspending an agent harness

`[harness].suspended` lists the harness ids ddflow neither offers nor writes for (default
`["glm"]`: ZCode, paused until the agent's code is of good quality). The descriptor stays; adopt,
setup and onboard skip the agent, and `ddflow harness list` shows it as SUSPENDED. All four
routes make the same change: the config file (`[harness]` / `suspended = []`);
`ddflow harness resume glm` or `ddflow harness suspend <id>` (or `ddflow config --set
harness.suspended '[]'`); over MCP `ddflow_hooks` with `action=harness_resume harness=glm` (or
`harness_suspend`); or a plain prompt to the agent, for example: "Resume ZCode support" or
"Stop offering Qodo in adopt".
