"""The `[hooks]` section: what the PreToolUse guard refuses (DX-forbidden-commands-hook).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob

#: What `[hooks].refresh_on_upgrade` accepts (WF-hooks-drift-doctor).
HOOK_REFRESH_ON_UPGRADE = ("off", "propose", "apply")


@declare("hooks")
@dataclass
class HooksConfig:
    """The PreToolUse guard `ddflow hooks install --claude` adds: commands an agent is
    told never to run, refused before they run."""

    forbidden_commands: list[str] = knob(
        factory=lambda: [
            "pkill",
            "killall",
            "git stash",
            "git push",
            "git reset --hard @primary",
            "rm -rf .ddflow",
            "--force",
            "--force-with-lease",
        ],
        doc="Commands the PreToolUse hook (`ddflow hooks install --claude`) refuses in a Bash tool call, naming the safe alternative. Each entry is a word sequence matched, in order, against every command of a pipeline or `;`/`&&` list: `git stash` matches `git -C x stash push`, `--force` matches that flag anywhere, `rm -rf .ddflow` matches `rm -fr ./.ddflow`. A trailing `@primary` makes the entry apply only in the primary checkout, not in an item's worktree. Anything in allowed_commands is exempt. An instruction in a prompt is not enforcement: three subagents ran pkill against the brief that said never. The operator lifts an entry for ONE session with the environment variable DDFLOW_HOOKS_ALLOW (comma-separated entries, or `all`), and for the project by editing this list; [] turns the guard off. Every refusal is recorded as a session note (source forbidden-command) that `ddflow report` lists.",
    )
    allowed_commands: list[str] = knob(
        factory=lambda: ["ddflow review --force --reason", "ddflow cleanup --force"],
        doc="Commands exempt from forbidden_commands, in the same word-sequence form: the `--force` verbs ddflow itself declares and gates, `ddflow review --force --reason \"...\"` for an extra review round and `ddflow cleanup --force` (it moves a worktree whole into the salvage folder instead of deleting it; an open item's tree still needs the operator's approval). A command matching an entry here is allowed even when it also matches a forbidden one. An entry that starts `ddflow <verb>` matches only when <verb> is the subcommand that runs, never a word elsewhere on the line.",
    )
    shell_tools: list[str] = knob(
        factory=list,
        doc="Extra tool names, beside the built-in shell tools and the `[hooks] shell_tools` each harness descriptor declares, whose `command` the lane guard (`ddflow.services.swarm.lanehooks_check`, run by a lane's private hook and a plugin-based harness) judges against forbidden_commands. Compared case-insensitively. [] (default) adds none: a new agent whose shell tool has another name lists it here, or declares it in its descriptor.",
    )
    fixture_max_age_months: int = knob(
        default=6,
        doc="A recorded payload fixture or a walked tier-2 checklist older than this many whole months is flagged for re-recording: by `ddflow harness record <id>`, and in the fixture gap report. A flag, never a failure.",
    )
    fixture_max_reply_bytes: int = knob(
        default=65536,
        doc="`ddflow harness record` keeps an MCP reply in session/mcp.json up to this many bytes, after redaction. A longer reply is replaced by `_truncated` with its size and this cap, so a fixture never reads as complete when it is not.",
    )

    plugin_timeout_s: int = knob(
        default=60,
        check=int_at_least(1),
        doc='Seconds the project plugin ddflow writes for a plugin-style harness (a descriptor with `[hooks] style = "plugin"`) waits for one `ddflow hooks run` before it gives up and lets the turn go on (the hook fails open). The value is written into the plugin file by `ddflow hooks install --harness <id>`, so a change takes effect at the next install. The lane-private guard plugin of a launched kilo or opencode lane waits the same time for one lease check, then allows the call unchecked and says so; it takes the value at each launch.',
    )

    refresh_on_upgrade: str = knob(
        "propose",
        doc='Whether `ddflow upgrade` refreshes the managed harness hooks (`.claude/settings.json`, `.gemini/settings.json`): a hook the descriptor expects but the settings lack, or one whose `ddflow:begin` stamp is older than the running ddflow. `propose` (default): the plan lists each older or missing hook and `ddflow upgrade --apply` re-installs it, backing the file up first (the same consent the other managed files get). `apply`: the same re-install; it is the explicit "always" this project chose. `off`: `ddflow upgrade` never touches a harness hook, so an `--apply` leaves a stale or missing one alone. The doctor note and the brief line still report the drift whatever the policy; the fix is `ddflow hooks install --harness <id>`.',
        choices=HOOK_REFRESH_ON_UPGRADE,
        strictest=(
            "propose",
            "a bad value still proposes each refresh but applies none without --apply",
        ),
    )
