"""The Claude Code SessionStart hook: the brief arrives without anyone asking for it.

Everything else in ddflow's session start is a REQUEST -- the MCP instructions say "call
ddflow_brief first", the rules file says it again -- and a request is exactly what a
model skips after a context compaction. The source projects learned this the hard way:
their OptMem store had to be read first every session, and the rule saying so was prose.
A SessionStart hook is the one mechanism Claude Code runs itself, and its stdout is added
to the session's context. So the brief, the operational memory and any crashed work
waiting for recovery reach the agent whether or not it remembers to ask.

This module only edits `.claude/settings.json`; what the hook PRINTS is
`api.setup.hooks(action="session-start")`.

Two properties, both load-bearing:

* **It never replaces a hook it does not own.** The projects this was built for already
  run SessionStart hooks (a worktree-sync check, a toolchain bootstrap). Ours is found by
  its command line, added beside them, and removed alone.
* **It refuses to touch a settings file it cannot parse.** Rewriting an invalid file
  would drop whatever the operator was halfway through writing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from ..config import Config
from ..infra import tomlcfg
from ..infra import worktree as W
from ..infra.fsio import Managed, NewerContent, RegionError, Unreadable, read_json
from ..infra.log import running_version
from . import harnessreg as HR
from .enforce import backup_edited, command_line
from .settings_recording import recording
from .swarm.lanehooks_check import write_tool_matcher

#: What identifies OUR hook among the operator's: the subcommand it runs. Matched as a
#: substring of the command, because the interpreter path in front of it varies.
MARKER = "hooks session-start"
#: The events Claude Code fires SessionStart for. `compact` matters most: it is the
#: moment the model loses the rules it was given at the start.
MATCHER = "startup|resume|clear|compact"
#: The PreCompact hook: `ddflow hooks pre-compact` records what the session was doing
#: before Claude Code compacts it (B195). No matcher: it fires for manual and auto alike.
PRECOMPACT_MARKER = "hooks pre-compact"
PRECOMPACT_EVENT = "PreCompact"
#: The prompt-capture hook: runs `ddflow hooks prompt` with the harness's JSON on stdin.
PROMPT_MARKER = "hooks prompt"
#: Claude Code's event for "the user submitted a prompt".
PROMPT_EVENT = "UserPromptSubmit"
CLAUDE_SETTINGS = ".claude/settings.json"
#: The Claude Code tools that write files. The project pre-tool hook matches them (beside
#: ``Bash``) so a write outside the agent's own live lease is refused before it runs; the
#: ``Bash`` matcher keeps refusing the forbidden commands (LK-write-hook-wire).
WRITE_MATCHER = "Edit|Write|MultiEdit|NotebookEdit"
PRETOOL_MATCHER = f"Bash|{WRITE_MATCHER}"


@dataclass(frozen=True)
class HookSpec:
    """One harness hook ddflow owns: where it lives and what it runs.

    `hooks install/uninstall/status`, `adopt` and `launchers` all read `HOOKS`, so they
    cannot disagree about which hooks are ddflow's, which file holds each, or which
    `--claude` flag refreshes it.
    """

    agent: str  #: the harness, as `hooks install --<agent>` names it
    name: str  #: the `ddflow hooks <name>` subcommand it runs
    event: str  #: the harness event it fires on
    file: str  #: the repo-relative settings file that holds it
    matcher: str | None  #: the group's matcher; None for an event that takes none
    purpose: str  #: what the install message says it buys
    extra: str = ""  #: arguments appended to the subcommand
    fail_open: bool = True  #: `|| true`: never fail the harness turn it observes
    #: The subcommand the hook runs when that is no longer its `name` (a renamed command,
    #: D-compat): the hook's IDENTITY stays `name`, so a hook installed under the old
    #: command is refreshed in place, never orphaned beside a second one.
    run: str = ""
    #: The shared handler event (`pre_tool`): the line is then `hooks run <event_id> --harness
    #: <agent>`, built from the row's own agent, so the row names no harness id in a string.
    event_id: str = ""
    #: Seconds the harness lets the hook run (0 = its default). Rows stay in seconds;
    #: `install_spec` converts to the descriptor's timeout_unit when it writes.
    #: SessionEnd has 1.5 s by default, which a log fold cannot fit.
    timeout: int = 0
    #: Run it in the background (`async: true`), so a fold does not delay each turn.
    background: bool = False
    #: Its reply is a DECISION the harness must wait for (the Stop hook's continuation block,
    #: P-agent-parity.continuation): never `async`, and an `async` left on the entry is removed.
    blocking: bool = False
    #: The setting (`section.key`) that needs this hook: with it `off` the hook is not installed,
    #: and nobody is told that it is missing (`wanted`). "" = always.
    needs: str = ""

    @property
    def subcommand(self) -> str:
        """The `ddflow` arguments the hook line runs."""
        if self.event_id:
            return f"hooks run {self.event_id} --harness {self.agent}"
        return f"hooks {self.run or self.name}"

    @property
    def marker(self) -> str:
        """The hook's IDENTITY, which never changes with the command it runs. A hook entry
        is ours when its stamped region (`hooks/<name>`, the one managed-region grammar,
        D-doc-regions) is there, or, for an entry written before the stamp, when its line
        runs this text."""
        return f"hooks {self.name}"

    @property
    def flag(self) -> str:
        """The `ddflow hooks install` flag that writes (and refreshes) it."""
        return f"--{self.agent}" if self.agent == "claude" else f"--harness {self.agent}"


#: A table row for each harness the legacy table covers: the agent named once, not per row.
_claude = partial(HookSpec, "claude")

#: Every harness hook ddflow installs. Git hooks are not here: they are files, not
#: settings entries, and `enforce._hooks()` is their one table.
HOOKS: tuple[HookSpec, ...] = (
    _claude(
        "session-start",
        "SessionStart",
        CLAUDE_SETTINGS,
        MATCHER,
        "every session starts with the ddflow brief",
        fail_open=False,
        run="run session_start --harness claude",
    ),
    _claude(
        "pre-compact",
        PRECOMPACT_EVENT,
        CLAUDE_SETTINGS,
        None,
        # Not "every operator prompt is recorded", which it said until Ba0febd9946.
        "the session's state is recorded before every compaction",
        run="run pre_compact --harness claude",
    ),
    _claude(
        "stop",
        "Stop",
        CLAUDE_SETTINGS,
        None,
        "what the session is doing is recorded after each turn, and ddflow decides whether "
        "it continues ([continuation])",
        run="run stop --harness claude",
        blocking=True,  # its {"decision": "block"} reply must reach Claude before it stops
    ),
    _claude(
        "subagent-stop",
        "SubagentStop",
        CLAUDE_SETTINGS,
        None,
        "a subagent that stops with its item unfinished is asked once what it waits for "
        "([continuation].unfinished_lane)",
        run="run subagent_stop --harness claude",
        blocking=True,
        needs="continuation.unfinished_lane",
    ),
    _claude(
        "session-end",
        "SessionEnd",
        CLAUDE_SETTINGS,
        None,
        "the session's end is recorded with what it was doing",
        run="run session_end --harness claude",
        timeout=30,  # the harness default of 1.5 s cannot fit a log fold
    ),
    _claude(
        "prompt",
        PROMPT_EVENT,
        CLAUDE_SETTINGS,
        None,
        "every operator prompt is recorded",
        run="run prompt --harness claude",
    ),
    _claude(
        "pre-tool",
        "PreToolUse",
        CLAUDE_SETTINGS,
        PRETOOL_MATCHER,
        "commands an agent is told never to run (pkill, git stash, git push, force flags) are "
        "refused before they run, and a file write outside its lease ([hooks].forbidden_commands "
        "and [locks].mode)",
        run="run pre_tool --harness claude",
    ),
)


def spec(agent: str, name: str) -> HookSpec:
    """The table row for `agent`'s `name` hook; KeyError when ddflow has none."""
    for h in HOOKS:
        if h.agent == agent and h.name == name:
            return h
    raise KeyError(f"no {agent} {name} hook")


def command(h: HookSpec) -> str:
    """The shell line `h` runs, through `enforce.command_line`'s launcher fallback."""

    line = command_line(h.subcommand, extra=h.extra, refresh=f"ddflow hooks install {h.flag}")
    return line + " || true" if h.fail_open else line


def _unit_factor(agent: str) -> int:
    """How many of the harness's hook-timeout units make one second."""
    hooks = HR.get(agent).hooks
    return HR.HOOK_TIMEOUT_FACTORS[hooks.timeout_unit] if hooks else 1


def _config(repo: Path) -> Config:
    """The config in force for the checkout ``repo``: its committed layer under the PRIMARY's
    machine-local one, so a linked worktree's settings file is the one the primary writes."""
    try:
        primary = W.repo_root(repo)
    except W.GitError:
        return Config.load(repo)
    same = primary.resolve() == Path(repo).resolve()
    return Config.load(primary, committed=None if same else Path(repo))


def matcher_of(repo: Path, h: HookSpec) -> str | None:
    """The matcher `h` is installed with: its row's, and the project's own write tools."""
    if h.name == "pre-tool" and h.matcher:
        return write_tool_matcher(h.matcher, _config(repo).locks.write_tools)
    return h.matcher


def wanted(repo: Path, h: HookSpec) -> bool:
    """Whether this project's settings ask for `h` (`HookSpec.needs`)."""
    if not h.needs:
        return True
    section, _, key = h.needs.partition(".")
    return getattr(getattr(_config(repo), section), key) != "off"


def install_spec(repo: Path, h: HookSpec) -> str:
    """Add (or refresh) `h` in its settings file. The matcher of one already there stays
    (`hook_matcher.widen` is the person's). One whose setting is off is taken out; "" when it was
    not there."""
    if not wanted(repo, h):
        return uninstall_spec(repo, h)
    matcher = matcher_of(repo, h)
    return install(
        repo,
        command(h),
        event=h.event,
        marker=h.marker,
        matcher=matcher,
        rel=h.file,
        purpose=h.purpose,
        # The one emit point, so every caller (install, upgrade repair) writes the unit the
        # harness reads; rows stay in seconds (Bac45a9a5d9).
        timeout=h.timeout * _unit_factor(h.agent),
        background=h.background,
        blocking=h.blocking,
    )


def uninstall_spec(repo: Path, h: HookSpec) -> str:
    """Take `h` out of its settings file; "" for one that is neither there nor wanted."""
    if not wanted(repo, h) and state_spec(repo, h)[0] is False:
        return ""
    return uninstall(repo, event=h.event, marker=h.marker, rel=h.file)


def state_spec(repo: Path, h: HookSpec) -> tuple[bool | None, str]:
    return state(repo, event=h.event, marker=h.marker, rel=h.file)


def stale_stamp(repo: Path, h: HookSpec) -> bool:
    """Is our hook there, but its managed region stamped with a ddflow OLDER than the running
    one? The old unstamped command form ``stale()`` reports carries no region/stamp, so that is
    NOT this: a stamp that is present but behind (a 0.2.4 PreToolUse block under a running
    0.2.12)."""
    path = settings_path(repo, h.file)
    try:
        data = _read(path)
    except SettingsError:
        return False
    region = _region(h.marker)
    for g in _groups(data, h.event):
        for hook in _hooks_of(g, path):
            if not _ours(hook, h.marker):
                continue
            try:
                if region.state(str(hook.get("command", ""))) == "older":
                    return True
            except RegionError:
                continue
    return False


def drift_state(repo: Path, h: HookSpec) -> str:
    """How our ``h`` hook sits against the running ddflow, from its managed region's stamp:

    * ``missing`` -- our hook is not in its settings file;
    * ``off``     -- nor should it be: the setting that needs it is off;
    * ``older``   -- its region is stamped at an older version, or is the old unstamped
      command form (both predate the running ddflow);
    * ``newer``   -- a newer ddflow wrote it (upgrade ddflow, not this);
    * ``edited``  -- the region body was changed by hand, or its markers are broken;
    * ``current`` -- stamped for this ddflow;
    * ``unknown`` -- the settings file could not be read.

    `doctor`, the brief and `upgrade --plan` all read this one source so they cannot disagree
    about which hooks drift."""
    path = settings_path(repo, h.file)
    try:
        data = _read(path)
    except SettingsError:
        return "unknown"
    region = _region(h.marker)
    found = False
    states: set[str] = set()
    for g in _groups(data, h.event):
        for hook in _hooks_of(g, path):
            if not _ours(hook, h.marker):
                continue
            found = True
            if h.blocking and "async" in hook:  # an older ddflow made it fire-and-forget
                states.add("older")
            try:
                states.add(region.state(str(hook.get("command", ""))))
            except RegionError:
                states.add("edited")
    if not found:
        return "missing" if wanted(repo, h) else "off"
    if "newer" in states:
        return "newer"
    if "edited" in states:
        return "edited"
    if states & {"older", "absent"}:
        return "older"
    return "current"


def hook_drift_lines(repo: Path, adopted: set[str]) -> list[str]:
    """One line per adopted harness whose managed hooks are older than the running ddflow or
    missing, for `ddflow doctor` and `ddflow brief`:

        ``N harness hook(s) older than ddflow X or missing (ddflow hooks install
        --harness claude)``

    A hook whose settings file could not be read is not counted as missing: it is unknown,
    which `harness doctor` reports separately. Empty when every managed hook is current."""
    running = running_version()
    drifted = [
        h for h in HOOKS if h.agent in adopted and drift_state(repo, h) in ("older", "missing")
    ]
    counts: dict[str, int] = {}
    for h in drifted:
        counts[h.agent] = counts.get(h.agent, 0) + 1
    return [
        f"{n} harness hook(s) older than ddflow {running} or missing "
        f"(ddflow hooks install --harness {agent})"
        for agent, n in sorted(counts.items())
    ]


def stale(repo: Path, h: HookSpec) -> bool:
    """Is our hook there, but written as an older ddflow wrote it (``hooks session-start``,
    ``hooks prompt --claude``) instead of ``hooks run <event> --harness <id>``?

    Both forms work; the old subcommands are kept as aliases (D-compat-r2). The new form
    is the one every agent shares, so an upgrade moves the line (`install_spec` rewrites it
    in place, keeping the operator's other hooks).
    """
    path = settings_path(repo, h.file)
    try:
        data = _read(path)
        lines = [
            str(x.get("command", ""))
            for g in _groups(data, h.event)
            for x in _hooks_of(g, path)
            if _ours(x, h.marker)
        ]
    except SettingsError:
        return False
    return bool(lines) and not any(h.subcommand in line for line in lines)


def settings_path(repo: Path, rel: str = CLAUDE_SETTINGS) -> Path:
    """The PROJECT settings file: committed, so every clone and worktree gets the hook."""
    return Path(repo) / rel


class SettingsError(ValueError):
    """The settings file exists and is not a JSON object; nothing was written."""


class NewerSettings(SettingsError):
    """A hook entry a NEWER ddflow wrote: not downgraded (D-compat 2), a refusal (exit 3,
    "upgrade ddflow to >= X") rather than a failure."""


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = read_json(path)
    if not isinstance(data, Unreadable):
        return data
    if data.kind == "invalid":
        raise SettingsError(f"{path} is not valid JSON ({data.detail}); not touching it")
    if data.kind == "unreadable":
        # Not a JSONDecodeError, so it escaped every handler and crashed `hooks status`
        # on a file ddflow never wrote (roborev 826).
        raise SettingsError(f"{path} could not be read ({data.detail}); not touching it")
    raise SettingsError(f"{path} is not a JSON object; not touching it")


def _hooks_of(group: Any, path: Path) -> list[Any]:
    """A SessionStart group's hook list; a non-list is refused, not iterated.

    `{"hooks": 5}` in a group -- another tool's bug, a manual edit -- crashed status,
    install and uninstall with a TypeError instead of the refusal this module promises
    for a file it cannot make sense of (rubber-duck).
    """
    if not isinstance(group, dict):
        return []
    hooks = group.get("hooks")
    if hooks is None:
        return []
    if not isinstance(hooks, list):
        raise SettingsError(
            f"{path}: a SessionStart group's `hooks` is not a list; not touching it"
        )
    return hooks


def _ours(hook: Any, marker: str = MARKER) -> bool:
    """Whether a settings entry is ddflow's: it holds the stamped region `_region(marker)`
    -- an identity that survives a rename of the subcommand it runs -- or, written before
    the stamp or by an older ddflow, its command line runs the subcommand `marker` names."""
    if not isinstance(hook, dict):
        return False
    command = str(hook.get("command", ""))
    try:
        if _region(marker).owns(command):
            return True
    except RegionError:
        pass  # broken markers: fall back to the command text
    return marker in command


def _region(marker: str) -> Managed:
    """The stamped region a hook command is written as (fsio.Managed, `hooks/<name>`): a
    shell comment above and below the command line, so the entry says which ddflow wrote
    it and an older one cannot downgrade it. A shell ignores the comments."""
    return Managed(marker.replace(" ", "/"), open="#", close="")


def _groups(data: dict[str, Any], event: str = "SessionStart") -> list[Any]:
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return []
    groups = hooks.get(event)
    return groups if isinstance(groups, list) else []


def installed(repo: Path, **kw: Any) -> bool:
    """True only when our hook is demonstrably there; see `state` for "could not tell"."""
    return state(repo, **kw)[0] is True


def state(
    repo: Path,
    *,
    event: str = "SessionStart",
    marker: str = MARKER,
    rel: str = CLAUDE_SETTINGS,
) -> tuple[bool | None, str]:
    """(installed?, why). None means the settings file could not be read -- which is
    NOT the same as "not installed", and reporting it as that told an operator to
    install a hook into a file ddflow would then refuse to touch (roborev 826)."""
    try:
        data = _read(settings_path(repo, rel))
    except SettingsError as exc:
        return None, str(exc)
    path = settings_path(repo, rel)
    try:
        on = any(_ours(h, marker) for g in _groups(data, event) for h in _hooks_of(g, path))
    except SettingsError as exc:
        return None, str(exc)
    return on, ""


def _entry_options(timeout: int, background: bool) -> dict[str, Any]:
    """The entry fields a table row's `timeout` and `background` write. A row that sets
    neither leaves the operator's own `timeout` or `async` on the entry alone."""
    opts: dict[str, Any] = {}
    if timeout:
        opts["timeout"] = timeout
    if background:
        opts["async"] = True
    return opts


def _refreshed(
    region: Managed, have: str, command: str, fresh: str, path: Path, event: str
) -> tuple[str, bool]:
    """The command line a refresh writes over `have`, and whether `have` had been edited."""
    try:
        owned = region.owns(have)
        wanted = region.splice(have, command) if owned else fresh
        return wanted, owned and region.state(have) == "edited"
    except NewerContent as exc:
        raise NewerSettings(f"{path}: the ddflow {event} hook: {exc}") from exc
    except RegionError as exc:
        raise SettingsError(f"{path}: the ddflow {event} hook: {exc}") from exc


def _current(h: dict, wanted: str, have: str, opts: dict, blocking: bool) -> bool:
    """Is the entry already what ddflow would write (command, type, options; no `async` on a
    blocking hook)?"""
    return (
        wanted == have
        and h.get("type") == "command"
        and all(h.get(k) == v for k, v in opts.items())
        and not (blocking and "async" in h)
    )


def _refreshed_entry(h: dict, wanted: str, opts: dict, blocking: bool) -> dict:
    """The entry with ddflow's command and options; the operator's other keys kept, except an
    `async` on a hook whose reply is a decision the harness must wait for."""
    kept = {k: v for k, v in h.items() if not (blocking and k == "async")}
    return {**kept, "type": "command", "command": wanted, **opts}


def install(
    repo: Path,
    command: str,
    *,
    event: str = "SessionStart",
    marker: str = MARKER,
    matcher: str | None = MATCHER,
    rel: str = CLAUDE_SETTINGS,
    purpose: str = "",
    timeout: int = 0,
    background: bool = False,
    blocking: bool = False,
) -> str:
    """Add (or refresh) our hook for `event`, leaving every other hook exactly as it was.

    `purpose` is what the message says the hook buys; `install_spec` passes the table's.
    """
    path = settings_path(repo, rel)
    data = _read(path)
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SettingsError(f"{path}: `hooks` is not an object; not touching it")
    groups = hooks.setdefault(event, [])
    if not isinstance(groups, list):
        raise SettingsError(f"{path}: `hooks.{event}` is not a list; not touching it")
    region = _region(marker)
    opts = _entry_options(timeout, background)
    entry: dict[str, Any] = {"type": "command", "command": region.render(command), **opts}
    for g in groups:
        for i, h in enumerate(_hooks_of(g, path)):
            if _ours(h, marker):
                have = str(h.get("command", ""))
                wanted, edited = _refreshed(region, have, command, entry["command"], path, event)
                if _current(h, wanted, have, opts, blocking):
                    return f"the ddflow {event} hook is already in {path}"
                saved = backup_edited(repo, path, "command") if edited else ""
                g["hooks"][i] = _refreshed_entry(h, wanted, opts, blocking)
                _write(path, data)
                return f"updated the ddflow {event} hook in {path}{saved}"
    groups.append({"matcher": matcher, "hooks": [entry]} if matcher else {"hooks": [entry]})
    _write(path, data)
    if not purpose:
        purpose = next((h.purpose for h in HOOKS if h.event == event and h.marker == marker), "")
    return f"added a {event} hook to {path}" + (f": {purpose}" if purpose else "")


def uninstall(
    repo: Path,
    *,
    event: str = "SessionStart",
    marker: str = MARKER,
    rel: str = CLAUDE_SETTINGS,
) -> str:
    """Remove OUR hook only; drop a group only if ours was all it held."""
    path = settings_path(repo, rel)
    if not path.exists():
        return f"no {path}; nothing to remove"
    data = _read(path)
    groups = _groups(data, event)
    removed = 0
    kept_groups = []
    for g in groups:
        if not isinstance(g, dict):
            kept_groups.append(g)
            continue
        hooks = _hooks_of(g, path)
        rest = [h for h in hooks if not _ours(h, marker)]
        removed += len(hooks) - len(rest)
        if rest or not hooks:
            kept_groups.append({**g, "hooks": rest} if hooks else g)
    if not removed:
        return f"no ddflow {event} hook in {path}"
    if kept_groups:
        data["hooks"][event] = kept_groups
    else:
        del data["hooks"][event]
        if not data["hooks"]:
            del data["hooks"]
    _write(path, data)
    return f"removed the ddflow {event} hook from {path}"


def _write(path: Path, data: dict[str, Any]) -> None:
    """Atomically: a truncate-then-write interrupted midway leaves an EMPTY settings
    file, which `_read` takes as `{}` -- the operator's permissions and hooks gone, and
    the next install reporting success over the loss (roborev 826)."""

    text = json.dumps(data, indent=2) + "\n"
    with recording(path, text):
        tomlcfg.atomic_write(path, text)
