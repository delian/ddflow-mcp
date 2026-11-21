# Hooks

    ddflow hooks install            install the git commit hook (pre-commit + commit-msg checks)
    ddflow hooks install --claude   install the harness hooks (.claude/settings.json)
    ddflow hooks install --gemini   install the harness hooks (.gemini/settings.json)
    ddflow hooks status             what is installed, and whether it matches the policy
    ddflow harness doctor           drift between a harness descriptor and the repo

The commit hook is `ddflow`'s own enforcement: the pre-commit check refuses an unleased
edit, the commit-msg check the item trailer. The harness hooks are what an agent gets
without asking — the SessionStart hook that puts the brief in every session, the Stop and
SessionEnd hooks that record what a session did (so recovery infers nothing from heartbeats),
the PreToolUse guard that refuses forbidden commands before they run.

`ddflow doctor` and `ddflow brief` report drift in one line each:

    N harness hook(s) older than ddflow X or missing (ddflow hooks install --harness claude)

A hook is "older" when its `ddflow:begin` stamp predates the running version, "missing"
when the descriptor expects it and the settings lack it.

## Refreshing them on upgrade

When a hook is older than the running ddflow or missing, `ddflow upgrade --plan` lists it in
its `hooks` category and `ddflow upgrade --apply` re-installs it, backing the settings file
up first. Who may do that re-install is one knob:

    ddflow config hooks.refresh_on_upgrade off      never touch a harness hook on upgrade
    ddflow config hooks.refresh_on_upgrade propose  list it and re-install on --apply (default)
    ddflow config hooks.refresh_on_upgrade apply    the explicit "always refresh"

Four ways to set it: the config key `[hooks].refresh_on_upgrade`, the CLI above,
the MCP `ddflow_upgrade` action with `apply: "hooks"`, and the driver line
`docs/ddflow/drivers/implement-phase.md`. The doctor note and the brief line are always
shown, whatever the policy: the policy governs the refresh, not the report.
