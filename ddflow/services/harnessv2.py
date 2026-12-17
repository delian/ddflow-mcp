"""Descriptor v2: the sections agent parity needs, and the names reserved for later tasks.

Same three-valued rule as the rest of the descriptor (see ``harnessreg``): a section left
out is NOT VERIFIED, ``none = true`` is a documented absence, values are the fact. Every
section of the schema is reserved HERE, once; later tasks only fill values. This module
imports no other harness module, so ``harnessreg`` can import it freely.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ..adapters.tools import version_at_least as _at_least


class DescriptorError(ValueError):
    """A descriptor that is malformed; the message names the file and the field."""


#: How an agent is kept working after it would stop.
CONTINUATION_MECHANISMS = frozenset(
    {
        "stop-hook-block",
        "followup-message",
        "plugin-idle-prompt",
        "plugin-agent-end",
        "external-driver",
        "none",
    }
)

#: The loop primitive a harness runs the orchestration wave loop under. Every value is a
#: BACKGROUND primitive on purpose: the wave orchestration must never block the operator's
#: main chat with a foreground loop, so no "goal" or "foreground" value exists to pick, and
#: disabling the section is the record's ``none = true`` field, never a loop value.
ORCHESTRATION_LOOPS = frozenset(
    {
        "background-subagents",  # background task subagents (Kilo's `task` tool)
        "self-paced-command",  # a self-paced slash command (Claude Code's /loop)
        "subtask",  # a background subtask agent (opencode)
        "second-window",  # a second window / terminal process (VS Code)
    }
)

#: Loop primitives whose lane CAN complete (return a final result and end its turn). A
#: resume a completing lane schedules for after that turn is dropped by the harness at
#: completion, so such a loop MUST name an ``orchestration.keepalive`` -- how the lane keeps
#: its own session alive across waits -- instead of relying on a self-scheduled wakeup
#: (Bbc611c0165). ``self-paced-command`` and ``second-window`` run until they stop
#: themselves (the loop primitive is its own keepalive), so they are exempt.
COMPLETABLE_LOOPS = ("background-subagents", "subtask")

#: How a lane keeps its OWN session alive across a completable loop's waits, so it never
#: completes prematurely and its claim lease cannot lapse while work or a wait is in flight.
ORCHESTRATION_KEEPALIVES = frozenset(
    {
        "session-goal",  # the lane wraps the wave loop in its own session goal (alive across turns)
        "in-process-wait",  # the lane blocks in a live `ddflow wait` process until the scope drains
        "persistent-process",  # a persistent background process (inherit/persistent lifetime)
    }
)


#: How much of the model and its use the agent exposes. ``unknown`` is the fallback for a
#: field nobody has verified -- a descriptor must not guess a value it has not sourced.
MODEL_VISIBILITIES = frozenset({"visible", "hidden", "unknown"})

#: Where the agent exposes per-use/per-run cost. ``none`` is a documented absence.
COST_EXPOSURES = frozenset({"per_run", "per_turn", "none", "unknown"})

#: How the model is chosen for a spawned subagent. ``env`` is a shared environment knob;
#: ``none`` is a documented absence.
SUBMODEL_CONTROLS = frozenset({"per_spawn", "per_file", "env", "none", "unknown"})

#: The orchestration patterns the agent offers an orchestrator.
PATTERNS = frozenset({"router", "planner_executor", "subagents", "best_of_n", "council"})


@dataclass(frozen=True)
class Detect:
    """How a running agent is recognised."""

    none: bool = False
    client_names: tuple[str, ...] = ()  #: MCP clientInfo.name values
    env: tuple[str, ...] = ()  #: environment variables that only this agent sets
    process_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class Headless:
    """Running the agent unattended. Permission flags live in [autonomy], referenced by id."""

    none: bool = False
    argv: tuple[str, ...] = ()  #: command template; placeholders are the driver's
    model_flag: str = ""
    effort_flag: str = ""
    #: For an agent with no effort flag whose MODEL ID takes it: the effort is appended to the
    #: model_flag value after this separator (opencode "#": provider/model#high).
    effort_suffix: str = ""
    mcp_flag: str = ""  #: how MCP servers are injected at launch
    autonomy: str = ""  #: a profile id of [autonomy].profiles
    max_turns_flag: str = ""
    #: A turn cap EVERY lane gets when its template names none (0 = none): an agent whose own default
    #: is unlimited (Hermes: agent.max_turns) must never run a lane uncapped. Needs max_turns_flag.
    max_turns_default: int = 0
    #: Arguments ONLY a launched lane adds after the template's own (Hermes: its provider and toolsets):
    #: a smoke run or any other use of ``argv`` stays the plain command.
    lane_argv: tuple[str, ...] = ()
    #: The flag that carries the lane route's endpoint URL (``--base-url``): for an agent that takes the
    #: provider on its command line rather than in a file.
    base_url_flag: str = ""
    output_flag: str = ""
    output_format: str = ""
    resume_flag: str = ""
    #: The flag that carries the lane's working directory ({dir}); absent = the process cwd only.
    dir_flag: str = ""
    #: The flag that hands over the private task file ({prompt_file}), always the LAST flag (kilo
    #: and opencode take a list); absent = the prompt goes on stdin.
    file_flag: str = ""
    #: The flag a ONE-SHOT run (a spawn plan's process argv) gives the task text after (copilot's
    #: `-p <text>`: its positional word is a subcommand); absent = the text is a positional word.
    #: A launched lane keeps stdin or ``file_flag``.
    prompt_flag: str = ""
    #: The variables the agent reads its API KEY from (codex CODEX_API_KEY, gemini GEMINI_API_KEY):
    #: a route lane hands the key under these names ONLY, by name (read live at launch, never
    #: written); absent = the key keeps the route's own variable name.
    key_env: tuple[str, ...] = ()
    #: The variable that carries the route's endpoint URL to the agent (qwen OPENAI_BASE_URL);
    #: one of base_url_flag, base_url_env or a {base_url} [mcp].config_route must carry it.
    base_url_env: str = ""
    #: Fixed, NON-secret values a route lane sets (copilot COPILOT_PROVIDER_TYPE = openai).
    lane_env: dict[str, str] = field(default_factory=dict)
    exit_codes: dict[str, str] = field(default_factory=dict)  #: code -> meaning
    #: Flag giving a run a PRIVATE server that ends with it, where the agent otherwise uses a
    #: shared background service that outlives the run; absent = no such service.
    standalone_flag: str = ""
    #: First version with the flag ("2", "2.4"); absent = all. Older or unread: not passed.
    standalone_since: str = ""
    #: The agent's OWN command ending what a lane left running, run under the lane HOME at
    #: cleanup; first word = the binary. Absent = the run's end ends the agent.
    lane_end_argv: tuple[str, ...] = ()
    lane_end_since: str = ""  #: first version with the command; absent = all
    #: Path under the lane HOME that exists only while there is something to end: the command
    #: runs only when it exists. Absent = always.
    lane_end_when: str = ""
    #: Key of the JSON file ``lane_end_when`` holding the pid the command signals: it then runs
    #: only when that process is alive and lives in the lane home (HOME or cwd).
    lane_end_pid_key: str = ""
    lane_end_timeout_s: int = 0  #: required

    def standalone_args(self, version: str, read: bool = True) -> tuple[str, ...]:
        """The private-server flag for ``version``; () when absent, older or unread."""
        ok = self.standalone_flag and _applies(self.standalone_since, version, read)
        return (self.standalone_flag,) if ok else ()

    def lane_end_for(self, version: str, read: bool = True) -> tuple[str, ...]:
        """The end-of-lane command for ``version``; () as above."""
        ok = self.lane_end_argv and _applies(self.lane_end_since, version, read)
        return self.lane_end_argv if ok else ()


#: A ``*_since`` value: dotted whole numbers.
_VERSION = re.compile(r"\d+(?:\.\d+)*")


def version_at_least(version: str, since: str) -> bool | None:
    """Is ``version`` (a version line) at or after ``since`` ("2.4")? The one comparison of
    ``adapters.tools`` (a pre-release is before its release); no ``since`` is True, a version
    with no number is None."""
    return _at_least(version or "", since) if since else True


def _applies(since: str, version: str, read: bool) -> bool:
    """No condition, or a READ version that meets it."""
    return not since or (bool(read) and version_at_least(version, since) is True)


@dataclass(frozen=True)
class Continuation:
    none: bool = False
    mechanism: str = ""  #: one of CONTINUATION_MECHANISMS
    cap: int = 0  #: the most continuations the mechanism allows
    goal_command: str = ""
    loop_guard: str = ""
    #: the stop payload's key that reports the session's still-running background subagents (a
    #: count, a list or a map); "" = the harness does not report them (the core then never waits)
    background_field: str = ""


@dataclass(frozen=True)
class Orchestration:
    """How the harness runs the ddflow wave loop, as data.

    The loop is harness-agnostic: read ``ddflow next``'s ready set, CLAIM each ready item,
    fan each claimed item to a subagent by its ``tier`` hint, re-read ``next`` after each
    merge or park, wait in the background (never a foreground poll), persist the wave
    position, and stop only on an empty scope (no ready, held, blocked or in-flight items)
    or a question/operator gate. This record names a harness's primitives for those steps;
    its driver delta and command/agent files are the emitted prose instances.
    """

    none: bool = False
    loop: str = ""  #: one of ORCHESTRATION_LOOPS — always a BACKGROUND primitive
    dispatch: str = ""  #: the subagent fan-out primitive (one claimed item per ready id)
    wait: str = ""  #: the wait primitive (background process + `ddflow wait`)
    keepalive: str = ""  #: how the lane stays alive across waits (one of ORCHESTRATION_KEEPALIVES)
    persist: str = ""  #: where the wave position persists and resumes
    stop: str = ""  #: the ONLY stops: empty scope, or the question/ask/approval operator gates


@dataclass(frozen=True)
class Meters:
    none: bool = False
    context: str = ""  #: where context use is read from
    quota: str = ""  #: where remaining quota is read from


@dataclass(frozen=True)
class Caps:
    none: bool = False
    mcp_tools: int = 0
    instructions_bytes: int = 0
    subagent_depth: int = 0


@dataclass(frozen=True)
class Autonomy:
    """Unattended permission settings: profile id -> flags, and the files that hold them."""

    none: bool = False
    profiles: dict[str, str] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)  #: repo path -> what it holds


@dataclass(frozen=True)
class Telemetry:
    none: bool = False
    transcript_path: str = ""
    transcript_format: str = ""
    otel: str = ""


@dataclass(frozen=True)
class Capabilities:
    """What the agent exposes and offers an orchestrator, as data. Each ``*_source`` is the
    file and key that set the field; a field nobody verified stays ``unknown`` (``patterns``
    empty) and is never guessed. Verified values must cite their ``*_source``."""

    none: bool = False
    model_visibility: str = "unknown"  #: one of MODEL_VISIBILITIES
    model_visibility_source: str = ""  #: file and key that set it (e.g. settings.json@model)
    cost_exposed: str = "unknown"  #: one of COST_EXPOSURES
    cost_exposed_source: str = ""
    subagent_model_control: str = "unknown"  #: one of SUBMODEL_CONTROLS
    subagent_model_control_source: str = ""
    patterns: tuple[str, ...] = ()  #: subset of PATTERNS
    patterns_source: str = ""


@dataclass(frozen=True)
class Reserved:
    """A section whose name is reserved; its owner task defines the keys. Until then it
    holds ``none`` or free string values."""

    none: bool = False
    values: dict[str, str] = field(default_factory=dict)


#: Typed v2 sections, parsed with the strict loader.
V2_SECTIONS: dict[str, type] = {
    "detect": Detect,
    "headless": Headless,
    "continuation": Continuation,
    "orchestration": Orchestration,
    "meters": Meters,
    "caps": Caps,
    "autonomy": Autonomy,
    "telemetry": Telemetry,
    "capabilities": Capabilities,
}

#: Reserved names, one definition each; the owner fills them (see the task's note).
RESERVED_SECTIONS = (
    "research",
    "plan",
    "bot",
    "adapters",
    "spawn",
    "doors",
    "acp",
    "platform",
    "governor",
    "test",
)


def parse_reserved(table: Any, where: str) -> Reserved:
    """``none = true`` or string values only; anything else names the key."""
    if not isinstance(table, dict):
        raise DescriptorError(f"{where}: expected a table")
    none = table.get("none", False)
    if type(none) is not bool:
        raise DescriptorError(f"{where}.none: expected bool, got {type(none).__name__}")
    values = {k: v for k, v in table.items() if k != "none"}
    for k, v in values.items():
        if not isinstance(v, str):
            raise DescriptorError(f"{where}.{k}: expected str, got {type(v).__name__}")
    return Reserved(none=none, values=values)


def check_table(table: Any, name: str, where: str) -> None:
    """Checks on the RAW table of a v2 section, where "was a value given" is known exactly
    (a falsy value such as ``subagent_depth = 0`` is still a fact)."""
    if not isinstance(table, dict):
        return  # _build names the wrong type
    keys = set(table) - {"none"}
    if not table:
        raise DescriptorError(f"{where}: [{name}] is empty: omit it or say none = true")
    if not keys and table.get("none") is not True:
        raise DescriptorError(f"{where}: [{name}] gives no values: omit it or say none = true")
    _membership(
        name, table.get("mechanism"), "continuation.mechanism", CONTINUATION_MECHANISMS, where
    )
    _membership(name, table.get("loop"), "orchestration.loop", ORCHESTRATION_LOOPS, where)
    _membership(
        name, table.get("keepalive"), "orchestration.keepalive", ORCHESTRATION_KEEPALIVES, where
    )
    _membership(
        name,
        table.get("model_visibility"),
        "capabilities.model_visibility",
        MODEL_VISIBILITIES,
        where,
    )
    _membership(name, table.get("cost_exposed"), "capabilities.cost_exposed", COST_EXPOSURES, where)
    _membership(
        name,
        table.get("subagent_model_control"),
        "capabilities.subagent_model_control",
        SUBMODEL_CONTROLS,
        where,
    )
    _check_capabilities_table(name, table, where)
    _check_orchestration_table(name, table, keys, where)
    _check_headless_table(name, table, where)
    _check_none_and_continuation_table(name, table, keys, where)


def _check_capabilities_table(name: str, table: dict, where: str) -> None:
    if name != "capabilities":
        return
    patterns = table.get("patterns")
    if patterns is not None and (
        not isinstance(patterns, list)
        or not all(isinstance(p, str) and p in PATTERNS for p in patterns)
    ):
        raise DescriptorError(
            f"{where}: capabilities.patterns must be a list of {sorted(PATTERNS)}"
        )


def _check_orchestration_table(name: str, table: dict, keys: set, where: str) -> None:
    if name != "orchestration":
        return
    if keys and table.get("loop") is None:
        raise DescriptorError(f"{where}: orchestration.loop names the wave loop primitive")
    _require_orchestration_keepalive(table, where)


#: One flag word: a dash, then no whitespace (``--dir``, ``-f``).
_FLAG = re.compile(r"-{1,2}[A-Za-z0-9][^\s]*")


def _check_headless_table(name: str, table: dict, where: str) -> None:
    if name != "headless":
        return
    if table.get("autonomy") == "":
        raise DescriptorError(f"{where}: headless.autonomy must name an [autonomy].profiles id")
    for key in ("dir_flag", "file_flag", "prompt_flag", "standalone_flag"):
        val = table.get(key)
        if val not in (None, "") and not (isinstance(val, str) and _FLAG.fullmatch(val)):
            raise DescriptorError(f"{where}: headless.{key} must be one flag word such as --dir")
    _check_effort_suffix(table, where)
    _check_route_env(table, where)
    _check_agent_service(table, where)


def _check_effort_suffix(table: dict, where: str) -> None:
    val = table.get("effort_suffix")
    if val in (None, ""):
        return
    if not isinstance(val, str) or any(c.isspace() for c in val):
        raise DescriptorError(f"{where}: headless.effort_suffix must be a separator such as #")
    if not table.get("model_flag"):
        raise DescriptorError(f"{where}: headless.effort_suffix needs headless.model_flag")
    if table.get("effort_flag"):
        raise DescriptorError(f"{where}: headless.effort_suffix and effort_flag are two forms: one")


def _since(v: Any) -> bool:
    return isinstance(v, str) and bool(_VERSION.fullmatch(v))


#: The private-server flag and the end-of-lane command: key -> (the fact it needs, valid, why).
_SERVICE_RULES: dict[str, tuple[str, Any, str]] = {
    "standalone_since": ("standalone_flag", _since, "must be a dotted version such as 2.4"),
    "lane_end_since": ("lane_end_argv", _since, "must be a dotted version such as 2.4"),
    "lane_end_argv": (
        "lane_end_timeout_s",
        lambda v: isinstance(v, list) and len(v) > 1 and all(isinstance(w, str) and w for w in v),
        "must be the binary and at least one more word",
    ),
    "lane_end_when": (
        "lane_end_argv",
        lambda v: isinstance(v, str) and v[:1] not in "/~" and ".." not in v.split("/"),
        "must be a path inside the lane home",
    ),
    "lane_end_pid_key": ("lane_end_when", lambda v: isinstance(v, str), "must be a JSON key"),
    "lane_end_timeout_s": ("lane_end_argv", lambda v: type(v) is int and v > 0, "must be > 0"),
}


def _check_agent_service(table: dict, where: str) -> None:
    for key, (fact, valid, why) in _SERVICE_RULES.items():
        val = table.get(key)
        if val in (None, "", []):
            continue
        if fact and not table.get(fact):
            raise DescriptorError(f"{where}: headless.{key} needs headless.{fact}")
        if not valid(val):
            raise DescriptorError(f"{where}: headless.{key} {why}")


#: An environment variable name a descriptor may route a value into.
_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
#: Names a route lane never sets from a descriptor: the launcher owns them.
ROUTE_ENV_RESERVED = frozenset(
    {"HOME", "PATH", "PWD", "TMPDIR", "USER", "SHELL", "LD_PRELOAD", "DDFLOW_AGENT"}
)


def _check_route_env(table: dict, where: str) -> None:
    """key_env, base_url_env and lane_env name plain upper-case variables the launcher does not own."""
    key_env = table.get("key_env") or []
    if not isinstance(key_env, (list, tuple)):
        raise DescriptorError(f"{where}: headless.key_env must be a list of variable names")
    names = list(key_env)
    if table.get("base_url_env"):
        names.append(table["base_url_env"])
    lane_env = table.get("lane_env") or {}
    if not isinstance(lane_env, dict) or not all(isinstance(v, str) for v in lane_env.values()):
        raise DescriptorError(f"{where}: headless.lane_env must map variable names to strings")
    names += list(lane_env)
    for n in names:
        if not isinstance(n, str) or not _ENV_NAME.fullmatch(n) or n in ROUTE_ENV_RESERVED:
            raise DescriptorError(
                f"{where}: headless.key_env, base_url_env and lane_env take upper-case variable "
                f"names other than {sorted(ROUTE_ENV_RESERVED)}; got {n!r}"
            )
    if len(names) != len(set(names)):
        raise DescriptorError(f"{where}: headless.key_env, base_url_env and lane_env repeat a name")


def _check_none_and_continuation_table(name: str, table: dict, keys: set, where: str) -> None:
    if "none" in table and table["none"] is True and keys:
        raise DescriptorError(f"{where}: [{name}] says none = true and also gives values")
    if name == "continuation" and keys & {"cap", "goal_command", "loop_guard", "background_field"}:
        if table.get("mechanism", "none") in ("none", ""):
            raise DescriptorError(
                f"{where}: continuation.cap, goal_command, loop_guard and background_field need a mechanism"
                " other than none"
            )


def _require_orchestration_keepalive(table: dict, where: str) -> None:
    """A BACKGROUND ``[orchestration]`` loop runs a lane that can complete (return a final
    result); a resume that lane schedules for after its turn is dropped at completion, so it
    must name a keepalive that keeps its own session alive across waits -- or its claim
    lapses to INTERRUPTED (Bbc611c0165)."""
    loop = table.get("loop")
    if loop in COMPLETABLE_LOOPS and not table.get("keepalive"):
        raise DescriptorError(
            f"{where}: orchestration.keepalive names how its {loop!r} loop keeps the "
            "lane's own session alive across waits; without one the lane can complete and "
            "its self-scheduled resume is dropped, lapsed its claim (Bbc611c0165)"
        )


def _membership(name: str, value: Any, field: str, vocab: frozenset, where: str) -> None:
    """Reject a value that is not in ``vocab``, for ``field`` when this section is ``name``.

    ``None`` is "absent" and is skipped by its caller's own needs; a non-string truthy
    value (``1``, ``true``) is still not a member and fails here, exactly as the
    built-record check did before the helper extracted it.
    """
    if name != field.partition(".")[0] or value is None:
        return
    if not isinstance(value, str) or value not in vocab:
        raise DescriptorError(f"{where}: {field} must be one of {sorted(vocab)}")


#: The keys of `[test]` (B-ac-smoke): how the live smoke harness detects and drives the agent.
TEST_KEYS = frozenset({"detect", "argv", "env_keys", "turn_flag", "exit_codes"})


def _validate_test(sec: Reserved, where: str) -> None:
    for k in sorted(set(sec.values) - TEST_KEYS):
        raise DescriptorError(f"{where}: unknown key test.{k} (one of {sorted(TEST_KEYS)})")
    codes = sec.values.get("exit_codes", "")
    if any(not c.strip().isdigit() for c in codes.split(",") if codes):
        raise DescriptorError(f"{where}: test.exit_codes is a comma list of integers")


#: The keys of `[spawn]` (P-spawn.descriptor): how delegation behaves, as flat dotted keys of one
#: table so the provenance overlay (`[facts."spawn.<key>"]`) names each. A key left out is NOT
#: VERIFIED; the value `unknown` says someone looked and could not tell; the value `none` (a text
#: key) or `no` (a three-valued key) is a documented absence. ``none = true`` is the whole
#: section documented absent.
SPAWN_TRI = frozenset({"yes", "no", "unknown"})
SPAWN_NATIVE_TRI = ("blocking", "background", "steer", "resume", "abort")
SPAWN_NATIVE_TEXT = ("tool", "result", "isolation", "model_param", "effort_param", "background_arg")
SPAWN_PROCESS_TEXT = ("launch", "session", "continue_flag", "steer", "abort", "server")
SPAWN_MANUAL_TEXT = ("open",)
#: Every key a descriptor may write in `[spawn]`, with the kind of its value.
SPAWN_KEYS: dict[str, str] = {
    **{f"native.{k}": "tri" for k in SPAWN_NATIVE_TRI},
    **{f"native.{k}": "text" for k in SPAWN_NATIVE_TEXT},
    "native.depth": "depth",
    **{f"process.{k}": "text" for k in SPAWN_PROCESS_TEXT},
    **{f"manual.{k}": "text" for k in SPAWN_MANUAL_TEXT},
}
#: `process.launch = "headless"` points at the descriptor's own `[headless]` argv.
SPAWN_LAUNCH_REF = "headless"


def spawn_value_problem(key: str, value: Any) -> str:
    """Why ``value`` is not a valid value of `[spawn]` key ``key`` ("" when it is)."""
    kind = SPAWN_KEYS.get(key)
    if kind is None:
        return f"unknown key spawn.{key} (one of {sorted(SPAWN_KEYS)})"
    if not isinstance(value, str):
        return f"spawn.{key} must be a string, got {type(value).__name__}"
    if kind == "tri" and value not in SPAWN_TRI:
        return f"spawn.{key} must be one of {sorted(SPAWN_TRI)} (three-valued), got {value!r}"
    if kind == "depth" and not (value in ("unknown", "none") or value.isdecimal()):
        return f"spawn.{key} must be a whole number, 'unknown' or 'none', got {value!r}"
    if kind == "text" and not value.strip():
        return f"spawn.{key} is empty: omit the key (NOT VERIFIED) or say 'unknown' or 'none'"
    return ""


def _validate_spawn(sec: Reserved, where: str) -> None:
    for k, v in sec.values.items():
        stripped = v.strip() if isinstance(v, str) else v
        if problem := spawn_value_problem(k, stripped):
            raise DescriptorError(f"{where}: {problem}")


@dataclass(frozen=True)
class Spawn:
    """The typed `[spawn]` section. ``values`` holds only what the descriptor (or an override)
    gave, so ``get`` of a key left out is ``None``: NOT VERIFIED, never a guessed default."""

    none: bool = False
    values: dict[str, str] = field(default_factory=dict)

    def get(self, key: str) -> str | None:
        """The value of dotted ``key`` (`native.blocking`); ``None`` when not given."""
        return self.values.get(key)

    def tri(self, key: str) -> str | None:
        """A three-valued key as yes | no | unknown; ``None`` when not given (NOT VERIFIED,
        never a guessed default — unlike ``unknown``, which says someone looked)."""
        return self.values.get(key)

    def route(self, name: str) -> dict[str, str]:
        """The keys of one route (`native`, `process`, `manual`) without the route prefix."""
        pre = f"{name}."
        return {k[len(pre) :]: v for k, v in self.values.items() if k.startswith(pre)}


def spawn_of(sec: Reserved | None) -> Spawn | None:
    """The typed view of a parsed `[spawn]` (``None`` when the descriptor has none)."""
    return (
        None
        if sec is None
        else Spawn(none=sec.none, values={k: v.strip() for k, v in sec.values.items()})
    )


def parse_spawn_overrides(entries: Any) -> dict[str, dict[str, str]]:
    """`harness.route.key=value` entries (the `[spawn].fact_overrides` knob) as
    ``{harness: {route.key: value}}``; a malformed entry or an invalid value names itself."""
    out: dict[str, dict[str, str]] = {}
    for entry in entries or ():
        left, eq, value = str(entry).partition("=")
        harness, dot, key = left.strip().partition(".")
        if not (eq and dot and harness and key):
            raise DescriptorError(f"spawn override {entry!r}: expected harness.route.key=value")
        if problem := spawn_value_problem(key, value.strip()):
            raise DescriptorError(f"spawn override {entry!r}: {problem}")
        out.setdefault(harness, {})[key] = value.strip()
    return out


def with_spawn_overrides(spawn: Spawn | None, overrides: dict[str, str]) -> Spawn | None:
    """``spawn`` with ``overrides`` laid over its values (every value is overridable)."""
    if not overrides:
        return spawn
    base = spawn.values if spawn and not spawn.none else {}
    return Spawn(values={**base, **overrides})


def validate_reserved(reserved: dict[str, Reserved], where: str) -> None:
    for name, sec in reserved.items():
        if sec.none == bool(sec.values):  # both set, or neither
            raise DescriptorError(f"{where}: [{name}] needs exactly one of none = true or values")
    if "test" in reserved:
        _validate_test(reserved["test"], where)
    if "spawn" in reserved:
        _validate_spawn(reserved["spawn"], where)


def validate(sections: dict[str, Any], where: str) -> None:
    """Cross-field checks for the v2 sections present in ``sections`` (name -> record)."""
    hl = sections.get("headless")
    if hl is not None and getattr(hl, "max_turns_default", 0) and not hl.max_turns_flag:
        raise DescriptorError(
            f"{where}: [headless].max_turns_default needs [headless].max_turns_flag"
        )
    for name, sec in sections.items():
        for k, v in vars(sec).items():
            if type(v) is int and v < 0:
                raise DescriptorError(f"{where}: [{name}].{k} must not be negative")
    _validate_continuation(sections.get("continuation"), where)
    _validate_headless(sections, where)
    _validate_orchestration(sections.get("orchestration"), where)
    _validate_capabilities(sections.get("capabilities"), where)


def _validate_continuation(cont: Any, where: str) -> None:
    if cont and (cont.cap or cont.goal_command or cont.loop_guard or cont.background_field):
        if cont.mechanism in ("", "none"):
            raise DescriptorError(
                f"{where}: continuation.cap, goal_command, loop_guard and background_field need a mechanism"
                " other than none"
            )
    if cont and cont.mechanism:
        _membership(
            "continuation", cont.mechanism, "continuation.mechanism", CONTINUATION_MECHANISMS, where
        )


def _validate_headless(sections: dict[str, Any], where: str) -> None:
    head = sections.get("headless")
    if head and head.autonomy:
        auto = sections.get("autonomy")
        if auto is None or auto.none or head.autonomy not in auto.profiles:
            raise DescriptorError(
                f"{where}: headless.autonomy {head.autonomy!r} is not an [autonomy].profiles id"
            )


def _validate_orchestration(orch: Any, where: str) -> None:
    if orch and orch.loop:
        _membership("orchestration", orch.loop, "orchestration.loop", ORCHESTRATION_LOOPS, where)


def _validate_capabilities(cap: Any, where: str) -> None:
    if not cap:
        return
    for field_name in ("model_visibility", "cost_exposed", "subagent_model_control"):
        value = getattr(cap, field_name)
        source = getattr(cap, f"{field_name}_source")
        # a verified (non-unknown) value must cite the file and key that set it, never guess.
        if value not in ("", "unknown") and not source.strip():
            raise DescriptorError(
                f"{where}: capabilities.{field_name} is {value!r} but "
                f"capabilities.{field_name}_source names no file and key that set it"
            )
    if cap.patterns and not cap.patterns_source.strip():
        raise DescriptorError(
            f"{where}: capabilities.patterns is {list(cap.patterns)!r} but "
            "capabilities.patterns_source names no file and key that set it"
        )
