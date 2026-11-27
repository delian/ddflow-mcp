"""The words of the `schedule` command that the CLI parser and its one MCP action share (constants
only: no COMMANDS here, so the scan of this package does not import it as a family)."""

from __future__ import annotations

TOOL = "ddflow_schedule"
READ_VERBS = ("list", "show", "search", "due", "preview", "tick", "trigger", "watch")
WRITE_VERBS = ("add", "edit", "remove", "enable", "disable", "pause", "append", "run", "binding")
VERBS = (*READ_VERBS, *WRITE_VERBS)
#: The CLI leaves, under both names of the command.
LEAVES = (
    *((v,) for v in VERBS if v not in ("trigger", "watch")),
    ("trigger", "list"),
    ("trigger", "show"),
    ("trigger", "evaluate"),
    ("watch", "list"),
    ("watch", "check"),
)
#: Every CLI flag of the verbs: the MCP tool takes them all in `args` (`field=value`, `@option=value`).
FLAGS = (
    "--tag",
    "--enabled",
    "--all",
    "--now",
    "--tz",
    "--count",
    "--dry-run",
    "--at",
    "--in",
    "--every",
    "--cron",
    "--calendar",
    "--every-days",
    "--every-tasks",
    "--every-phases",
    "--title",
    "--action",
    "--needs",
    "--scope",
    "--tags",
    "--set",
    "--from-file",
    "--allow-duplicate",
    "--reason",
    "--until",
)
