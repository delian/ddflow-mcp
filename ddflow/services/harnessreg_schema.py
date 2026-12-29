"""Split from `harnessreg` to keep each module under the size ratchet; `harnessreg` re-exports these names."""

from __future__ import annotations

from dataclasses import dataclass, field

from .mcpconfig import (
    SHAPE_COPILOT,
    SHAPE_CORDIS_PATCH,
    SHAPE_MCP_DOT_SERVERS,
    SHAPE_MCP_SERVERS,
    SHAPE_NONE,
    SHAPE_OPENCODE,
    SHAPE_SERVERS,
    SHAPE_TOML,
)

#: The lifecycle every agent's native events are mapped onto, handled once by the hook core.
CANONICAL_EVENTS = (
    "session_start",
    "prompt",
    "pre_tool",
    "post_tool",
    "pre_compact",
    "stop",
    "subagent_stop",
    "session_end",
)


#: Harness ids ddflow no longer supports, with the note a user gets instead of a crash
#: (D-retire-gemini-cli: Google retired the Gemini coding agent in favour of Antigravity).
RETIRED_HARNESSES: dict[str, str] = {
    "gemini": (
        "the Gemini CLI harness is retired (Google replaced the Gemini coding agent with "
        "Antigravity): ddflow no longer writes or reads .gemini configuration. Use "
        "`--harness antigravity`; an existing .gemini/ directory is left untouched and can "
        "be deleted by hand."
    ),
}


#: Hook styles: how an agent's hooks are configured and called.
HOOK_STYLES = frozenset(
    {
        "claude",
        "gemini",
        "copilot",
        "cursor",
        "cline",
        "cascade",
        "antigravity",
        "plugin",
        "toml_hooks",
        "none",
    }
)


#: Styles where ddflow runs as a command hook and needs a normalizer and an emitter.
COMMAND_HOOK_STYLES = HOOK_STYLES - {"plugin", "none"}


BLOCK_MODES = frozenset({"exit2", "json", "throw", "cancel", "none"})


#: The names `[hooks] deny` may take: the keys of `hookio.DENY_REPLIES` (a test pins the two
#: together) and "none". A name outside it would silently send no refusal, so it is refused.
DENY_DIALECTS = frozenset(
    {
        "none",
        "plain",
        "plain_deny_decision",
        "json_context",
        "silent_deny_block",
        "additional_context",
        "additional_context_snake",
        "decision_deny",
        "decision_block",
        "cancel",
        "exit2",
    }
)


#: Tri-state answers for "does it read X", with `nv` = not verified.
SUPPORT = frozenset({"yes", "no", "conditional", "config", "fallback", "nv"})


NATIVE_FORMS = frozenset({"whole", "block", "aider-conf"})


SHAPES = frozenset(
    {
        SHAPE_MCP_SERVERS,
        SHAPE_SERVERS,
        SHAPE_COPILOT,
        SHAPE_MCP_DOT_SERVERS,
        SHAPE_OPENCODE,
        SHAPE_TOML,
        SHAPE_CORDIS_PATCH,
        SHAPE_NONE,
    }
)


@dataclass(frozen=True)
class Mcp:
    path: str  #: project MCP config relative to the repo root; "" when none exists
    shape: str  #: one of the mcpconfig SHAPE_* constants
    note: str = ""  #: why this path and shape (what a probe or the docs showed)
    #: Where the agent records that a project MCP server is TRUSTED, for agents that start
    #: none they were not told to trust: the repo-relative settings file, the list that
    #: approves a server and the list that rejects one. All empty = NOT VERIFIED / none.
    approve_file: str = ""
    approve_key: str = ""
    #: What the user must do before the agent starts a project server, for an agent whose
    #: approval ddflow cannot read or write (it lives in the user's home). `harness doctor`
    #: lists it apart, never as a pass. Empty = none known.
    approve_hint: str = ""
    deny_key: str = ""
    #: A config file INSIDE the agent's own home directory that registers MCP servers, for an
    #: agent with no launch flag and no project file (Hermes: ``config.yaml``, ``mcp_servers``).
    #: A lane of such an agent gets a private home holding ddflow's one entry there, and
    #: ``home_env`` (the variable that moves the agent's home, e.g. ``HERMES_HOME``) points the
    #: agent at it. The four go together; all empty = the agent has no such door / NOT VERIFIED.
    config_file: str = ""  #: relative to the home directory, e.g. "config.yaml"
    config_format: str = ""  #: one of HOME_CONFIG_FORMATS
    config_key: str = ""  #: dotted key of the table that holds the servers, e.g. "mcp_servers"
    home_env: str = ""  #: the variable that points the agent at its home directory
    #: The directory under the user's home that ``home_env`` moves (``~/.<agent>``): a lane's
    #: consented login copies of files in it go into the lane's redirected home, where the agent
    #: looks. "" = nothing moves (the copies keep their path under the lane's HOME).
    user_home: str = ""
    #: Other variables that move this agent's config, data or session store away from HOME
    #: (``CLAUDE_CONFIG_DIR``): a lane does not inherit them, nor ``home_env``.
    home_vars: tuple[str, ...] = ()
    #: Settings (dotted key -> scalar literal) written beside the servers: the explicit allowlist,
    #: nothing else is ever written. A literal is typed by `lanes.home_config.scalar`.
    config_settings: dict[str, str] = field(default_factory=dict)
    #: Settings written beside the servers ONLY for a route lane, their values filled from the
    #: route: ``{base_url}`` (its endpoint) and ``{key_env}`` (the NAME of the agent's first
    #: ``[headless].key_env`` variable, never a key value). codex: model_providers.<id>.base_url
    #: and env_key. Same allowlist rule as config_settings.
    config_route: dict[str, str] = field(default_factory=dict)
    #: Keys added to ddflow's OWN server entry in a lane's home config (key -> scalar literal):
    #: codex ``required = "true"`` makes it wait for the server before the first turn.
    server_settings: dict[str, str] = field(default_factory=dict)
    #: The blocking pre-tool hook an agent reads from its redirected home: the file in that home,
    #: the flag that makes the agent run it unasked and the matcher of the tools to judge. All
    #: empty = no such door (NOT VERIFIED). The three go together and need ``config_file``.
    lane_hook_file: str = ""
    lane_hook_flag: str = ""
    lane_hook_matcher: str = ""
    #: names the agent's run stream gives the tools of ``lane_hook_matcher`` when it has its own words
    #: for them: what the supervisor looks for to tell whether the hook runs (B478b52204e)
    lane_hook_seen_as: tuple[str, ...] = ()
    #: The agent's MCP tool/request timeout, so a ddflow call that takes tens of seconds under load
    #: is not cut off (B-lane-mcp-timeout-under-load). ``tool_timeout_key`` is the key INSIDE the
    #: ddflow server entry (codex ``tool_timeout_sec``, opencode/kilo ``timeout``);
    #: ``tool_timeout_env`` is a variable the AGENT process reads instead (claude
    #: ``MCP_TOOL_TIMEOUT``). ``tool_timeout_unit`` is ``ms`` or ``s``; ``tool_timeout_s`` is the
    #: value a lane gets, in seconds (0 = leave the agent's own default). All empty = NOT VERIFIED:
    #: nothing is written, never a guessed key. ``tool_timeout_note`` says what was verified.
    tool_timeout_key: str = ""
    tool_timeout_env: str = ""
    tool_timeout_unit: str = ""
    tool_timeout_s: int = 0
    tool_timeout_note: str = ""
    #: The key INSIDE the ddflow server entry that approves the server's tool calls without a
    #: prompt (codex ``default_tools_approval_mode`` = ``approve``), so a headless lane's ddflow
    #: call is not rejected for want of an answer (Be8238800f6). Both empty = NOT set, never
    #: guessed; the key without a value (or the reverse) is refused.
    tool_approval_key: str = ""
    tool_approval_value: str = ""
    tool_approval_note: str = ""
    #: How long the agent's own SHELL tool lets one command run before killing it, in seconds
    #: (0 = not declared). A lane's `ddflow wait` must finish inside the shortest one:
    #: `agent.ask_wait_s` stays under every declared value (B-park-advice-wait-over-shell-timeout).
    shell_timeout_s: int = 0


@dataclass(frozen=True)
class Instructions:
    reads: tuple[str, ...] = ()  #: instruction files the agent reads
    agents_md: str = "nv"  #: SUPPORT value: does it read AGENTS.md
    claude_md: str = "nv"  #: SUPPORT value: does it read CLAUDE.md
    native_rank: int = 0  #: position among the native surfaces (listings keep a fixed order)
    native_path: str = (
        ""  #: the agent's own surface ddflow must also write; "" when AGENTS.md suffices
    )
    native_form: str = ""  #: one of NATIVE_FORMS
    native_why: str = ""  #: why AGENTS.md alone does not reach this agent


#: A ``[hooks.fields]`` table maps each of these fact names to a list of dotted stdin paths.
HOOK_FIELDS = frozenset({"session", "prompt", "source", "model", "cwd", "tool", "args", "command"})

#: Units a harness accepts for a hook timeout, and the conversion from seconds.
HOOK_TIMEOUT_FACTORS = {"s": 1, "ms": 1000}


@dataclass(frozen=True)
class Hooks:
    style: str
    file: str = ""  #: where the hook config lives, relative to the repo (or `~/`)
    fields: dict[str, tuple[str, ...]] = field(
        default_factory=dict
    )  #: [hooks.fields], stdin field paths by fact
    emitter: str = ""  #: the stdout emit VARIANT (resolved by the hook core's closed list)
    inject: tuple[str, ...] = ()  #: canonical events at which a hook's output reaches the model
    block: str = "none"  #: how a hook blocks: one of BLOCK_MODES
    #: the pre-tool DENY dialect (a key of `hookio.DENY_REPLIES`, or "none" for no reply);
    #: empty means the one the emit variant carries
    deny: str = ""
    #: tool names that run a shell command, besides the common ones (the guard judges their command)
    shell_tools: tuple[str, ...] = ()
    #: tools that schedule work, described by an `action` object `{type, command}`: a `shell`
    #: action's command is judged, a `prompt` one runs under the guard, any other is refused
    schedule_tools: tuple[str, ...] = ()
    #: tools that run something the call does not carry (resume a stored schedule): refused
    unseen_tools: tuple[str, ...] = ()
    #: file-write tool name -> the argument keys that name the path it writes, where those are
    #: outside the common keys (read from a recorded payload, never guessed)
    write_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: tool names that only read (the lane guard takes the union over every descriptor): never judged as writes
    read_tools: tuple[str, ...] = ()
    #: tool names a managed lane may never call (the lane guard refuses them, over every descriptor):
    #: a tool that ends the turn on a promise the headless run cannot keep, such as a scheduled wakeup
    lane_denied_tools: tuple[str, ...] = ()
    #: the harness's own question tools (also listed in `lane_denied_tools` so the hook sees the
    #: call): a lane's call is filed as a ddflow question instead of only refused
    question_tools: tuple[str, ...] = ()
    session_id: str = ""  #: stdin field that carries the session id
    events: dict[str, str] = field(default_factory=dict)  #: canonical event -> native name
    #: Harness unit for a hook timeout (rows' values stay in seconds until emission).
    timeout_unit: str = "s"


@dataclass(frozen=True)
class Plugin:
    none: bool = False
    mechanism: str = ""
    manifest: str = ""


@dataclass(frozen=True)
class Commands:
    none: bool = False
    dir: str = ""
    format: str = ""
    files: dict[str, str] = field(default_factory=dict)  #: repo path -> source under templates/


@dataclass(frozen=True)
class Skills:
    none: bool = False
    dir: str = ""


@dataclass(frozen=True)
class Subagents:
    none: bool = False
    dir: str = ""
    files: dict[str, str] = field(default_factory=dict)  #: repo path -> source under templates/


@dataclass(frozen=True)
class Env:
    session_id: tuple[str, ...] = ()  #: environment variables that carry the session id
    pid: tuple[str, ...] = ()  #: environment variables that carry the harness process id
    sessions_dir: str = ""  #: the dir of one `<pid>.json` per live session (sessionId, procStart)
    #: `session_id` is set in the agent's shell commands only, never for its MCP server
    shell_only: bool = False
    #: ddflow's project plugin sets the first `session_id` variable in each shell command
    plugin_export: bool = False


@dataclass(frozen=True)
class Worktrees:
    none: bool = False
    dir: str = ""


@dataclass(frozen=True)
class Transcripts:
    root: tuple[
        str, ...
    ] = ()  #: session transcript root dir(s) the harness writes, e.g. ~/.claude/projects


@dataclass(frozen=True)
class Verified:
    date: str
    sources: tuple[str, ...]
    record: str = ""  #: the research record this was read from
    probe: str = ""  #: the command run against a real binary, when one was on PATH
    unverified: tuple[str, ...] = ()  #: facts still NOT VERIFIED
