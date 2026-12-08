"""The harness registry: one TOML descriptor per coding agent, loaded into frozen records.

Everything ddflow knows about an agent used to be spread over parallel tables in
``adopt`` (its MCP file, its native rules surface, its slash-command files) and over
agent-name branches elsewhere. A descriptor in ``ddflow/harnesses/<id>.toml`` is the one
place that fact lives; ``adopt.AGENT_TARGETS``, ``NATIVE_RULES`` and ``AGENT_COMMANDS``
are views over it.

Three-valued, on purpose. Each optional section means one of:

* **absent**   -- NOT VERIFIED. Nobody has read a primary source for this fact. The
  registry returns ``None`` and a consumer must not guess.
* ``none = true`` -- documented as NOT PROVIDED by the agent (a verified absence).
* present with values -- the fact, with ``[verified]`` naming its sources and date.

Collapsing the first two is the failure this layout exists to prevent: "we do not know"
read as "it does not have one" silently drops an agent from a feature it supports.

The loader is strict. An unknown key, a wrong type, an id that differs from its file
name, a duplicate rank or an MCP shape ddflow cannot write is an error at load time,
because a typo in a descriptor is otherwise valid TOML that is silently ignored.

``hooks.emitter`` names the emit VARIANT (a closed list from ``services/engines/emit``) and
``hooks.fields`` is the stdin field map (a table of dotted paths, one list per fact); the
hook core resolves both (B-hx-hook-core). The registry only checks ``emitter`` is present
when the hook style is a command-hook style.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, get_args, get_origin, get_type_hints

from ..core.registry import Registry
from . import harnessfacts, harnessv2
from .harnessv2 import RESERVED_SECTIONS, V2_SECTIONS, DescriptorError, Reserved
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

#: The directory of descriptors, shipped inside the package.
HARNESS_DIR = Path(__file__).resolve().parent.parent / "harnesses"

#: Stems under ``HARNESS_DIR`` that are DATA for a subsystem, not harness descriptors:
#: ``usage.toml`` is the per-harness usage-semantics table (ORC-usage-semantics), read by
#: ``ddflow/services/metrics/usage_semantics.py``, and ``catalog.toml`` is the feature
#: catalog (PAR-catalog), read by ``ddflow/services/parity/catalog.py``; neither is a harness.
_NOT_HARNESS_STEMS = frozenset({"usage", "catalog"})


#: The lifecycle every agent's native events are mapped onto, handled once by the hook core.
CANONICAL_EVENTS = (
    "session_start",
    "prompt",
    "pre_tool",
    "post_tool",
    "pre_compact",
    "stop",
    "session_end",
)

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
    #: Settings (dotted key -> scalar literal) written beside the servers: the explicit allowlist,
    #: nothing else is ever written. A literal is typed by `lanes.home_config.scalar`.
    config_settings: dict[str, str] = field(default_factory=dict)
    #: Settings written beside the servers ONLY for a route lane, their values filled from the
    #: route: ``{base_url}`` (its endpoint) and ``{key_env}`` (the NAME of the agent's first
    #: ``[headless].key_env`` variable, never a key value). codex: model_providers.<id>.base_url
    #: and env_key. Same allowlist rule as config_settings.
    config_route: dict[str, str] = field(default_factory=dict)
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
    #: file-write tool name -> the argument keys that name the path it writes, where those are
    #: outside the common keys (read from a recorded payload, never guessed)
    write_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: tool names that only read (the lane guard takes the union over every descriptor): never judged as writes
    read_tools: tuple[str, ...] = ()
    session_id: str = ""  #: stdin field that carries the session id
    events: dict[str, str] = field(default_factory=dict)  #: canonical event -> native name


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


@dataclass(frozen=True)
class Harness:
    """One agent. Optional sections are ``None`` when NOT VERIFIED (see the module doc)."""

    id: str
    rank: int  #: position in the listings; a descriptor file has no order of its own
    family: str  #: the lineage whose config conventions it shares
    delta: str  #: filename under `templates/drivers/deltas/`
    mcp: Mcp
    verified: Verified
    title: str = ""  #: the product's display name; the id when a descriptor gives none
    instructions: Instructions | None = None
    hooks: Hooks | None = None
    plugin: Plugin | None = None
    commands: Commands | None = None
    skills: Skills | None = None
    subagents: Subagents | None = None
    env: Env | None = None
    worktrees: Worktrees | None = None
    transcripts: Transcripts | None = None
    #: Descriptor v2 (harnessv2): None = NOT VERIFIED, ``none = true`` = documented absent.
    detect: harnessv2.Detect | None = None
    headless: harnessv2.Headless | None = None
    continuation: harnessv2.Continuation | None = None
    orchestration: harnessv2.Orchestration | None = None
    meters: harnessv2.Meters | None = None
    caps: harnessv2.Caps | None = None
    autonomy: harnessv2.Autonomy | None = None
    telemetry: harnessv2.Telemetry | None = None
    capabilities: harnessv2.Capabilities | None = None
    reserved: dict[str, Reserved] = field(default_factory=dict)  #: RESERVED_SECTIONS present
    facts: dict[str, dict[str, Any]] = field(default_factory=dict)  #: provenance (harnessfacts)
    given: tuple[str, ...] = ()  #: `section.key` of every key the file wrote, even a zero

    @property
    def spawn(self) -> harnessv2.Spawn | None:
        """The typed `[spawn]` section (P-spawn.descriptor); ``None`` = NOT VERIFIED."""
        return harnessv2.spawn_of(self.reserved.get("spawn"))


#: A ``dict[str, V]`` hint spells its value type as the second subscript arg (the key is always
#: ``str``); ``_TABLE_HINT_ARITY`` is that two-parameter form, ``_TABLE_VALUE_INDEX`` where V sits.
_TABLE_VALUE_INDEX = 1
_TABLE_HINT_ARITY = 2


def _check_table(value: Any, hint: Any, where: str) -> dict:
    """A ``dict[str, str]`` (a table of strings) or ``dict[str, tuple[str, ...]]`` (a fact table)."""
    if not isinstance(value, dict):
        raise DescriptorError(f"{where}: expected a table")
    args = get_args(hint)
    value_type = args[_TABLE_VALUE_INDEX] if len(args) == _TABLE_HINT_ARITY else str
    if get_origin(value_type) is not tuple:
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
            raise DescriptorError(f"{where}: expected a table of strings")
        return dict(value)
    out: dict[str, tuple[str, ...]] = {}
    for k, v in value.items():
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise DescriptorError(f"{where}.{k}: expected a list of strings")
        out[k] = tuple(v)
    return out


def _check_type(value: Any, hint: Any, where: str) -> Any:
    origin = getattr(hint, "__origin__", None)
    if origin is tuple:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise DescriptorError(f"{where}: expected a list of strings")
        return tuple(value)
    if origin is dict:
        return _check_table(value, hint, where)
    if hint is bool or hint is int or hint is str:
        # bool is an int in Python; a TOML `1` for a flag is a typo, not a flag.
        if type(value) is not hint:
            raise DescriptorError(f"{where}: expected {hint.__name__}, got {type(value).__name__}")
        return value
    raise DescriptorError(f"{where}: unsupported field type {hint!r}")  # pragma: no cover


def _build(cls: type, table: Any, where: str) -> Any:
    if not isinstance(table, dict):
        raise DescriptorError(f"{where}: expected a table")
    hints = get_type_hints(cls)
    names = {f.name for f in fields(cls)}
    unknown = sorted(set(table) - names)
    if unknown:
        raise DescriptorError(f"{where}: unknown key(s) {', '.join(unknown)}")
    kwargs = {k: _check_type(v, hints[k], f"{where}.{k}") for k, v in table.items()}
    try:
        return cls(**kwargs)
    except TypeError as exc:  # a required field is missing
        raise DescriptorError(f"{where}: {exc}") from exc


_SECTIONS: dict[str, type] = {
    "instructions": Instructions,
    "hooks": Hooks,
    "plugin": Plugin,
    "commands": Commands,
    "skills": Skills,
    "subagents": Subagents,
    "env": Env,
    "worktrees": Worktrees,
    "transcripts": Transcripts,
    **V2_SECTIONS,
}


def _validate_instructions(i: Instructions, where: str) -> None:
    for k in ("agents_md", "claude_md"):
        if getattr(i, k) not in SUPPORT:
            raise DescriptorError(f"{where}: instructions.{k} must be one of {sorted(SUPPORT)}")
    if bool(i.native_path) != bool(i.native_form) or bool(i.native_path) != bool(i.native_why):
        raise DescriptorError(
            f"{where}: instructions.native_path, native_form and native_why go together"
        )
    if i.native_form and i.native_form not in NATIVE_FORMS:
        raise DescriptorError(f"{where}: instructions.native_form must be {sorted(NATIVE_FORMS)}")


def _validate_hooks(hk: Hooks, where: str) -> None:
    if hk.style not in HOOK_STYLES:
        raise DescriptorError(f"{where}: hooks.style must be one of {sorted(HOOK_STYLES)}")
    if hk.block not in BLOCK_MODES:
        raise DescriptorError(f"{where}: hooks.block must be one of {sorted(BLOCK_MODES)}")
    if hk.deny and hk.deny not in DENY_DIALECTS:
        raise DescriptorError(f"{where}: hooks.deny must be one of {sorted(DENY_DIALECTS)}")
    bad = sorted(set(hk.events) - set(CANONICAL_EVENTS))
    if bad:
        raise DescriptorError(f"{where}: hooks.events has non-canonical key(s) {', '.join(bad)}")
    bad = sorted(set(hk.fields) - HOOK_FIELDS)
    if bad:
        raise DescriptorError(f"{where}: hooks.fields has unknown fact(s) {', '.join(bad)}")
    bad = sorted(set(hk.inject) - set(hk.events))
    if bad:
        raise DescriptorError(f"{where}: hooks.inject names event(s) with no mapping: {bad}")
    if hk.style == "none" and (hk.events or hk.inject or hk.file):
        raise DescriptorError(f"{where}: hooks.style 'none' takes no file, events or inject")
    if hk.style in COMMAND_HOOK_STYLES and not (hk.emitter and hk.file):
        raise DescriptorError(f"{where}: a {hk.style!r} hook style needs file, emitter")


def _validate_surfaces(h: Harness, where: str) -> None:
    for name in ("plugin", "commands", "skills", "subagents", "worktrees", "env"):
        sec = getattr(h, name)
        if sec is None:
            continue
        has_values = any(v for k, v in vars(sec).items() if k != "none")
        none = getattr(sec, "none", False)  # [env] has no verified-absence form
        if none and has_values:
            raise DescriptorError(f"{where}: [{name}] says none = true and also gives values")
        if not none and not has_values:
            # An empty table is neither a fact nor a verified absence; leave the section out
            # (NOT VERIFIED) or say `none = true`.
            raise DescriptorError(f"{where}: [{name}] is empty: omit it or say none = true")


def _validate_spawn_launch(h: Harness, where: str) -> None:
    """`[spawn] process.launch = "headless"` points at `[headless]`, which must give an argv."""
    sp = h.spawn
    if sp is None or sp.get("process.launch") != harnessv2.SPAWN_LAUNCH_REF:
        return
    if h.headless is None or h.headless.none or not h.headless.argv:
        raise DescriptorError(
            f"{where}: spawn.process.launch = 'headless' needs a [headless] section with an argv"
        )


HOME_CONFIG_FORMATS = ("yaml", "toml", "json")
#: The route values a ``[mcp].config_route`` setting may name.
ROUTE_SLOTS = ("base_url", "key_env")
_ROUTE_SLOT = re.compile(r"\{(" + "|".join(ROUTE_SLOTS) + r")\}")
_KEY_PATH = re.compile(r"[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*")
_HOME_ENV = re.compile(r"[A-Z][A-Z0-9_]*")
#: Variables a descriptor must not name as the agent's home: the launcher sets or relies on them.
_NOT_A_HOME_ENV = frozenset({"HOME", "PATH", "PWD", "TMPDIR", "USER", "SHELL", "LD_PRELOAD"})


TIMEOUT_UNITS = ("ms", "s")


def _validate_tool_timeout(m: Mcp, where: str) -> None:
    named = bool(m.tool_timeout_key or m.tool_timeout_env)
    if m.tool_timeout_key and m.tool_timeout_env:
        raise DescriptorError(
            f"{where}: mcp.tool_timeout_key and tool_timeout_env are alternatives"
        )
    if named and m.tool_timeout_unit not in TIMEOUT_UNITS:
        raise DescriptorError(
            f"{where}: mcp.tool_timeout_unit must be one of {list(TIMEOUT_UNITS)}"
        )
    if m.tool_timeout_s < 0 or (m.tool_timeout_s > 0 and not named):
        raise DescriptorError(
            f"{where}: mcp.tool_timeout_s needs tool_timeout_key or tool_timeout_env, and >= 0 "
            "(0 leaves the agent's own default)"
        )
    if m.tool_timeout_env and (
        not _HOME_ENV.fullmatch(m.tool_timeout_env) or m.tool_timeout_env in _NOT_A_HOME_ENV
    ):
        raise DescriptorError(
            f"{where}: mcp.tool_timeout_env must be an upper-case variable name other than "
            f"{sorted(_NOT_A_HOME_ENV)}"
        )


def _validate_home_config(m: Mcp, where: str) -> None:
    group = (m.config_file, m.config_format, m.config_key, m.home_env)
    if any(group) != all(group):
        raise DescriptorError(
            f"{where}: mcp.config_file, config_format, config_key and home_env go together"
        )
    if not any(group):
        if m.config_settings or m.config_route:
            raise DescriptorError(
                f"{where}: mcp.config_settings and config_route need mcp.config_file"
            )
        return
    if m.config_format not in HOME_CONFIG_FORMATS:
        raise DescriptorError(
            f"{where}: mcp.config_format must be one of {list(HOME_CONFIG_FORMATS)}"
        )
    parts = m.config_file.split("/")
    if m.config_file.startswith("/") or "\\" in m.config_file or {"", ".", ".."} & set(parts):
        raise DescriptorError(
            f"{where}: mcp.config_file must be a plain relative path inside the home directory"
        )
    if not _KEY_PATH.fullmatch(m.config_key):
        raise DescriptorError(f"{where}: mcp.config_key must be a dotted key such as 'a.b'")
    if not _HOME_ENV.fullmatch(m.home_env) or m.home_env in _NOT_A_HOME_ENV:
        raise DescriptorError(
            f"{where}: mcp.home_env must be an upper-case variable name other than "
            f"{sorted(_NOT_A_HOME_ENV)}"
        )
    for key in m.config_settings:
        if not _KEY_PATH.fullmatch(key):
            raise DescriptorError(f"{where}: mcp.config_settings key {key!r} is not a dotted key")
    _validate_config_route(m, where)


def _validate_config_route(m: Mcp, where: str) -> None:
    """config_route keys are dotted, new, and their values use only the route slots."""
    for key, value in m.config_route.items():
        if not _KEY_PATH.fullmatch(key) or key in m.config_settings:
            raise DescriptorError(
                f"{where}: mcp.config_route key {key!r} is not a dotted key or repeats config_settings"
            )
        left = _ROUTE_SLOT.sub("", value)
        if "{" in left or "}" in left:
            raise DescriptorError(
                f"{where}: mcp.config_route {key!r} may use only the slots {{base_url}} and {{key_env}}"
            )


def _validate_route_names(h: Harness, where: str) -> None:
    """A route variable must not be the home variable: the lane sets that one to the private home."""
    hl = h.headless
    if hl is None or not h.mcp.home_env:
        return
    route = {*hl.key_env, *([hl.base_url_env] if hl.base_url_env else []), *hl.lane_env}
    if h.mcp.home_env in route:
        raise DescriptorError(
            f"{where}: [headless] key_env, base_url_env and lane_env may not name mcp.home_env "
            f"{h.mcp.home_env!r}: the lane sets it to the private home"
        )


def _validate(h: Harness, where: str) -> None:
    _validate_home_config(h.mcp, where)
    _validate_tool_timeout(h.mcp, where)
    _validate_route_names(h, where)
    if h.mcp.shape not in SHAPES:
        raise DescriptorError(f"{where}: mcp.shape {h.mcp.shape!r} is not one of {sorted(SHAPES)}")
    if bool(h.mcp.approve_file) != bool(h.mcp.approve_key):
        raise DescriptorError(f"{where}: mcp.approve_file and mcp.approve_key go together")
    if h.mcp.deny_key and not h.mcp.approve_file:
        raise DescriptorError(f"{where}: mcp.deny_key needs mcp.approve_file and mcp.approve_key")
    if (h.mcp.shape == SHAPE_NONE) != (h.mcp.path == ""):
        raise DescriptorError(f"{where}: mcp.path is empty exactly when mcp.shape is 'none'")
    if not h.verified.sources:
        raise DescriptorError(f"{where}: [verified] must name at least one source")
    if h.instructions is not None:
        _validate_instructions(h.instructions, where)
    if h.hooks is not None:
        _validate_hooks(h.hooks, where)
    harnessv2.validate_reserved(h.reserved, where)
    harnessv2.validate({n: getattr(h, n) for n in V2_SECTIONS if getattr(h, n)}, where)
    _validate_surfaces(h, where)
    _validate_spawn_launch(h, where)
    harnessfacts.validate(h, where)


def parse(text: str, name: str) -> Harness:
    """Parse one descriptor's TOML; ``name`` is the file stem the id must equal."""
    where = f"{name}.toml"
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise DescriptorError(f"{where}: {exc}") from exc
    top = {k: raw.pop(k) for k in ("id", "rank", "family", "delta", "title") if k in raw}
    mcp = _build(Mcp, raw.pop("mcp", None), f"{where}[mcp]")
    verified = _build(Verified, raw.pop("verified", None), f"{where}[verified]")
    given = harnessfacts.given_keys(raw)
    overlay = harnessfacts.parse_overlay(raw.pop("facts", {}), where)
    sections = {}
    for key, cls in _SECTIONS.items():
        if key in raw:
            if key in V2_SECTIONS:
                harnessv2.check_table(raw[key], key, where)
            sections[key] = _build(cls, raw.pop(key), f"{where}[{key}]")
    reserved = {
        key: harnessv2.parse_reserved(raw.pop(key), f"{where}[{key}]")
        for key in RESERVED_SECTIONS
        if key in raw
    }
    if raw:
        raise DescriptorError(f"{where}: unknown top-level key(s) {', '.join(sorted(raw))}")
    for key, want in (("id", str), ("rank", int), ("family", str), ("delta", str), ("title", str)):
        if key not in top:
            if key == "title":  # optional
                continue
            raise DescriptorError(f"{where}: missing top-level key {key!r}")
        _check_type(top[key], want, f"{where}.{key}")
    h = Harness(
        **top, mcp=mcp, verified=verified, reserved=reserved, facts=overlay, given=given, **sections
    )
    if h.id != name:
        raise DescriptorError(f"{where}: id {h.id!r} must equal the file name {name!r}")
    _validate(h, where)
    return h


def _parse_dir(directory: Path) -> tuple[Harness, ...]:
    """Every descriptor under ``directory``, ranked, each file's id checked against its name."""
    found = [
        parse(p.read_text(encoding="utf-8"), p.stem)
        for p in sorted(directory.glob("*.toml"))
        if p.stem not in _NOT_HARNESS_STEMS
    ]
    ranks: dict[int, str] = {}
    for h in found:
        if h.rank in ranks:
            raise DescriptorError(f"{h.id}.toml: rank {h.rank} is also {ranks[h.rank]}'s")
        ranks[h.rank] = h.id
    return tuple(sorted(found, key=lambda h: h.rank))


_cache: dict[Path, tuple[Harness, ...]] = {}


def load(directory: Path | None = None) -> tuple[Harness, ...]:
    """Every descriptor under ``directory`` (default: the shipped set), ordered by rank."""
    root = directory or HARNESS_DIR
    if root not in _cache:
        _cache[root] = _parse_dir(root)
    return _cache[root]


def project_dir(root: Path) -> Path:
    """A project's descriptor overrides: ``.ddflow/harnesses.d`` (decision D-DRV-1: every
    descriptor value is data a project may override). A ``<id>.toml`` here replaces the
    shipped descriptor of the same id's rank and a new id adds an agent ddflow ships none
    for (bug B-drv-descriptor-override-missing)."""
    return Path(root) / ".ddflow" / "harnesses.d"


def load_in(root: Path | None, directory: Path | None = None) -> tuple[Harness, ...]:
    """The descriptors a project sees: the shipped set with the project's overrides applied.

    ``root`` is the project root; ``None`` means the shipped set only. Each override under
    ``project_dir(root)`` replaces the shipped descriptor of the same id, and one with no
    shipped counterpart adds an agent, all in rank order.
    """
    shipped = load(directory)
    if root is None:
        return shipped
    over_dir = project_dir(root)
    over = _parse_dir(over_dir) if over_dir.is_dir() else ()
    if not over:
        return shipped
    over_by_id = {h.id: h for h in over}
    merged = [over_by_id.get(h.id, h) for h in shipped] + [
        h for h in over if h.id not in {s.id for s in shipped}
    ]
    ranks: dict[int, str] = {}
    for h in merged:
        if h.rank in ranks:
            raise DescriptorError(f"{h.id}.toml: rank {h.rank} is also {ranks[h.rank]}'s")
        ranks[h.rank] = h.id
    return tuple(sorted(merged, key=lambda h: h.rank))


#: The shipped descriptors by id, in rank order, loaded on first use (`load`).
HARNESSES: Registry[Harness] = Registry(
    "harness", key=lambda h: h.id, order="registered", loader=load
)


def get(agent: str) -> Harness | None:
    """The descriptor for ``agent``, or ``None`` when ddflow has none."""
    return HARNESSES.get(agent)


def ids() -> list[str]:
    return HARNESSES.names()


def default_id() -> str:
    """The agent a command that is not told one acts for: the first by rank."""
    return load()[0].id


def title_of(agent: str) -> str:
    """The display name of ``agent``: its descriptor's ``title``, else its id."""
    h = get(agent)
    return (h.title or h.id) if h else agent


#: Environment variables an older ddflow or another tool already set for a session id; kept
#: after the descriptors' so nothing that worked stops working (D-compat-r2).
LEGACY_SESSION_ENV = ("DDFLOW_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID")


def session_pid_vars() -> tuple[str, ...]:
    """Every environment variable that names the harness process id, in rank order."""
    return tuple(var for h in load() for var in (h.env.pid if h.env else ()))


def session_dirs() -> tuple[str, ...]:
    """Every directory a harness keeps its live-session files in, in rank order."""
    return tuple(h.env.sessions_dir for h in load() if h.env and h.env.sessions_dir)


def session_env_vars() -> tuple[str, ...]:
    """Every environment variable that names a session id, in resolution order: ddflow's own,
    then each descriptor's ``[env] session_id`` (rank order), then the legacy names."""
    seen: dict[str, None] = {LEGACY_SESSION_ENV[0]: None}
    for h in load():
        for var in h.env.session_id if h.env else ():
            seen.setdefault(var)
    for var in LEGACY_SESSION_ENV:
        seen.setdefault(var)
    return tuple(seen)


def detect(environ: Mapping[str, str]) -> str:
    """The id of the harness whose session variable is set in ``environ``, or "" when none
    is or two different harnesses claim it (attribution never guesses between them)."""
    found = {
        h.id
        for h in load()
        for var in (h.env.session_id if h.env else ())
        if environ.get(var, "").strip()
    }
    return found.pop() if len(found) == 1 else ""


def session_fingerprint(environ: Mapping[str, str]) -> str:
    """One stable token for the harness session ``environ`` was started under: the claiming
    harness's id and its session variable's value, from ONE descriptor snapshot (the claim
    and the value cannot drift apart). With no session variable set, "" -- sessions cannot
    be told apart there, so identity records stay untagged."""
    claiming = ""  # the ONE harness whose session variable is set
    token = ""
    for h in load():
        for var in h.env.session_id if h.env else ():
            if environ.get(var, "").strip():
                if claiming and claiming != h.id:
                    return ""  # two harnesses claim the session: attribution never guesses
                claiming = h.id
                token = environ[var].strip()
    if not claiming:
        token = next(
            (
                environ.get(var).strip()
                for var in LEGACY_SESSION_ENV
                if environ.get(var, "").strip()
            ),
            "",
        )
        if not token:
            return ""
    return f"{claiming or '-'}:{token}"
