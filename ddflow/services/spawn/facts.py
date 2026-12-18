"""What is known about starting one harness as a worker: the descriptor first, else the shipped table.

A harness descriptor with a `[headless]` section (argv, model flag, autonomy profile) is read as it
is. One without is looked up in `templates/spawn_facts.toml`, which cites where each fact was read.
A harness in neither has no facts: `load` returns ``None`` and the plan falls to a printed brief,
it never guesses a flag (r-agent-parity: a fact nobody read is unverified).
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field, replace
from functools import cache
from typing import Any

from ...adapters.toml import DEFAULT as TOML
from ...core.digest import content_digest
from ...infra import paths
from .. import harnessreg, harnessv2
from ..facts import READABLE

DATA = "spawn_facts.toml"
#: The placeholders an argv template may carry; every other word is literal. `{prompt_file}` is
#: a file holding the brief (hermes `--query-file`): an argv with it takes no `{brief}` word.
BINARY, BRIEF, PROMPT_FILE = "{binary}", "{brief}", "{prompt_file}"


@dataclass(frozen=True)
class Native:
    """The caller's own subagent call, printed and never made by ddflow.

    Blocking and background values retain their descriptor provenance: a ``no`` or ``yes``
    lead whose fact is unverified is not a known-safe delegation contract.
    """

    tool: str
    arguments: dict[str, Any]
    status: str
    source: str
    unverified_args: tuple[str, ...] = ()
    blocking: str = "unknown"
    blocking_status: str = "unverified"
    background: str = "unknown"
    background_status: str = "unverified"
    background_arg: str = ""
    background_arg_status: str = "unverified"
    scopes: tuple[str, ...] = ()  #: qualified caller tool names that share this call contract
    message_arg: str = "prompt"
    name_arg: str = "description"
    name_disallowed: str = ""
    name_separator: str | None = None
    name_lowercase: bool = False
    name_max_chars: int = 0  #: zero leaves the generated name untruncated


@dataclass(frozen=True)
class Facts:
    harness: str
    binary: str
    argv: tuple[str, ...]
    status: str  #: verified | documented | unverified (descriptor facts keep their own word)
    source: str
    where: str  #: "descriptor" or "table": which of the two answered
    model_flag: str = ""
    model_format: str = ""
    effort_flag: str = ""
    effort_values: tuple[str, ...] = ()  #: empty with a flag: any value is passed through
    effort_suffix: str = ""  #: no flag: the effort is appended to the model id after this
    budget_flag: str = ""
    cwd_flag: str = ""  #: "" = the worker runs in the process's own cwd
    permissions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    permission_notes: dict[str, str] = field(default_factory=dict)
    native: Native | None = None
    unverified: tuple[str, ...] = ()
    #: The descriptor's typed `[spawn]` section with the config overrides laid over it.
    spawn: harnessv2.Spawn | None = None


@cache
def _table() -> dict[str, Any]:
    return TOML.read(paths.package_dir() / "templates" / DATA).get("harness", {})


def _tri_value(value: object) -> str:
    return value if isinstance(value, str) and value in harnessv2.SPAWN_TRI else "unknown"


def _native(raw: dict[str, Any] | None) -> Native | None:
    if not raw:
        return None
    return Native(
        tool=raw["tool"],
        arguments=dict(raw.get("arguments", {})),
        status=raw.get("status", "unverified"),
        source=raw.get("source", ""),
        unverified_args=tuple(raw.get("unverified_args", ())),
        blocking=_tri_value(raw.get("blocking")),
        blocking_status=raw.get("blocking_status", "unverified"),
        background=_tri_value(raw.get("background")),
        background_status=raw.get("background_status", "unverified"),
        background_arg=raw.get("background_arg", ""),
        background_arg_status=raw.get("background_arg_status", "unverified"),
        scopes=tuple(raw.get("scopes", ())),
        message_arg=raw.get("message_arg", "prompt"),
        name_arg=raw.get("name_arg", "description"),
        name_disallowed=raw.get("name_disallowed", ""),
        name_separator=raw.get("name_separator"),
        name_lowercase=raw.get("name_lowercase", False),
        name_max_chars=raw.get("name_max_chars", 0),
    )


def _from_table(harness: str, raw: dict[str, Any]) -> Facts:
    return Facts(
        harness=harness,
        binary=raw["binary"],
        argv=tuple(raw["argv"]),
        status=raw.get("status", "unverified"),
        source=f"{raw.get('source', '')} ({raw.get('read', 'undated')})",
        where="table",
        model_flag=raw.get("model_flag", ""),
        model_format=raw.get("model_format", ""),
        effort_flag=raw.get("effort_flag", ""),
        effort_values=tuple(raw.get("effort_values", ())),
        budget_flag=raw.get("budget_flag", ""),
        cwd_flag=raw.get("cwd_flag", ""),
        permissions={k: tuple(v) for k, v in raw.get("permissions", {}).items()},
        permission_notes=dict(raw.get("permission_notes", {})),
        native=_native(raw.get("native")),
        unverified=tuple(raw.get("unverified", ())),
    )


#: A table entry that is absent: every top-up field empty.
_NONE = Facts(harness="", binary="", argv=(), status="", source="", where="table")
_NO_BUDGET = "the descriptor names no budget flag: a cost cap is not enforced"


def _descriptor_argv(hl: Any) -> list[str]:
    """The descriptor's command with the executable as a placeholder, the prompt and output flags."""
    argv = list(hl.argv) if BINARY in hl.argv else [BINARY, *list(hl.argv)[1:]]
    if BRIEF not in argv and PROMPT_FILE not in argv:
        # `copilot -p <brief>` when the descriptor names a prompt flag; else the prompt follows the
        # command it gives (`grok -p <brief>`)
        flag = getattr(hl, "prompt_flag", "")
        argv += [flag, BRIEF] if flag else [BRIEF]
    if hl.output_flag:
        argv.append(hl.output_flag)
        if hl.output_format:
            argv.append(hl.output_format)
    return argv


def _descriptor_permissions(h: Any) -> dict[str, tuple[str, ...]]:
    profiles = h.autonomy.profiles if h.autonomy and not h.autonomy.none else {}
    return {pid: tuple(shlex.split(flags)) for pid, flags in profiles.items()}


def _unset(value: str | None) -> bool:
    return value is None or value == "unknown"


def _native_semantics(
    native: Native | None,
    h: Any,
    spawn: harnessv2.Spawn | None,
    over: dict[str, str] | None,
) -> Native | None:
    """Attach the typed descriptor's blocking facts without losing their provenance.

    An override changes the value but supplies no new evidence, so its safety status is
    ``unverified`` just like an overridden native tool. Table-only native calls keep the
    dataclass's conservative unknown defaults.
    """
    if native is None:
        return None
    changes: dict[str, str] = {}
    for name in ("blocking", "background", "background_arg"):
        key = f"native.{name}"
        value = spawn.get(key) if spawn is not None else None
        changes[name] = (value or "") if name == "background_arg" else _tri_value(value)
        changes[f"{name}_status"] = (
            "unverified"
            if over and key in over
            else h.facts.get(f"spawn.{key}", {}).get("s", "unverified")
        )
    return replace(native, **changes)


def _native_of(
    h: Any, spawn: harnessv2.Spawn | None, tab: Native | None, over: dict[str, str] | None = None
) -> Native | None:
    """The native call: the descriptor's `[spawn] native.tool` wins; `none` (or `none = true` for
    the whole section) documents that the native route is not provided (no native call, not even
    the table's top-up); a key left out (`None`) or `unknown` tops up from the table. Its status
    and source follow the winner: a tool given by an override is `unverified` and says so, never
    the provenance the descriptor recorded for the value it replaced."""
    if spawn is not None and spawn.none:
        return None
    tool = spawn.get("native.tool") if spawn else None
    if tool == "none":
        return None
    if _unset(tool):
        return _native_semantics(tab, h, spawn, over)
    if tab is not None and tab.tool == tool:
        if tab.scopes and not any(k.startswith("native.") for k in over or {}):
            # This table entry describes a narrower tool contract than the descriptor's
            # harness-wide facts. The planner only uses it when the caller exposes that tool.
            return tab
        return _native_semantics(tab, h, spawn, over)
    if over and "native.tool" in over:
        status, source = "unverified", f"override of {h.id} [spawn] native.tool"
    else:
        got = h.facts.get("spawn.native.tool", {})
        status, source = got.get("s", "unverified"), got.get("src", f"descriptor {h.id} [spawn]")
    args = tab.arguments if tab else {}
    native = Native(tool=str(tool), arguments=dict(args), status=status, source=source)
    return _native_semantics(native, h, spawn, over)


def _native_only(
    h: Any, spawn: harnessv2.Spawn, tab: Facts, none: bool, over: dict[str, str] | None = None
) -> Facts:
    """Facts for a descriptor with no `[headless]` process route. ``none`` is the descriptor
    documenting the process route as not provided (no table top-up); an absent `[headless]`
    tops up the table's process fields, as the `[headless]` path does."""
    return Facts(
        harness=h.id,
        binary="" if none else tab.binary,
        argv=() if none else tuple(tab.argv),
        status="" if none else tab.status,
        source=f"descriptor {h.id} [headless] none" if none else tab.source,
        where="descriptor",
        model_flag="" if none else tab.model_flag,
        model_format="" if none else tab.model_format,
        effort_flag="" if none else tab.effort_flag,
        effort_values=() if none else tab.effort_values,
        budget_flag="" if none else tab.budget_flag,
        cwd_flag="" if none else tab.cwd_flag,
        permissions={} if none else dict(tab.permissions),
        permission_notes={} if none else dict(tab.permission_notes),
        native=_native_of(h, spawn, tab.native, over),
        unverified=() if none else tuple(tab.unverified),
        spawn=spawn,
    )


def _no_process_route(
    h: Any, spawn: harnessv2.Spawn | None, tab: Facts, over: dict[str, str]
) -> Facts | None:
    """Facts of a descriptor with no `[headless]` argv, or ``None`` when it has nothing to say.

    `[spawn] none = true` alone says nothing about the process route (the table may answer);
    with `[headless] none = true` too both routes are documented absent: no table top-up."""
    headless_none = h.headless is not None and h.headless.none
    if spawn is None or (spawn.none and not headless_none):
        return None
    return _native_only(h, spawn, tab, headless_none, over)


def _from_descriptor(h: Any, over: dict[str, str] | None = None) -> Facts | None:
    """A descriptor's `[headless]` facts, topped up from the table where it has no field.

    A harness with no `[headless]` argv still contributes its typed `[spawn]` section (the
    native call): the process route is absent, the native route still reads `[spawn]`."""
    over = over or {}
    hl = h.headless
    raw = _table().get(h.id)
    tab = _from_table(h.id, raw) if raw else _NONE
    spawn = harnessv2.with_spawn_overrides(getattr(h, "spawn", None), over)
    if hl is None or hl.none or not hl.argv:
        return _no_process_route(h, spawn, tab, over)
    got = h.facts.get("headless.argv", {})
    suffix = getattr(hl, "effort_suffix", "")
    stream = hl.output_format.startswith("stream")
    unsaid = not tab.budget_flag and not any("budget" in u for u in tab.unverified)
    no_budget = (_NO_BUDGET,) if unsaid else ()
    table_status = (
        (f"table facts for {h.id} are {tab.status}",)
        if raw and tab.status not in ("verified", "documented")
        else ()
    )
    note = f"{hl.output_flag} {hl.output_format}: not run with the prompt flag by the descriptor"
    return Facts(
        harness=h.id,
        binary=hl.argv[0] if BINARY not in hl.argv else (raw or {}).get("binary", h.id),
        argv=tuple(_descriptor_argv(hl)),
        status=got.get("s", "unverified"),
        source=got.get("src", f"descriptor {h.id} [headless]"),
        where="descriptor",
        model_flag=hl.model_flag or tab.model_flag,
        model_format=tab.model_format,
        effort_flag="" if suffix else hl.effort_flag or tab.effort_flag,
        effort_suffix=suffix,
        effort_values=tab.effort_values,
        budget_flag=tab.budget_flag,
        cwd_flag=tab.cwd_flag,
        permissions=_descriptor_permissions(h) or dict(tab.permissions),
        permission_notes=dict(tab.permission_notes),
        native=_native_of(h, spawn, tab.native, over),
        unverified=(*tab.unverified, *no_budget, *table_status, *((note,) if stream else ())),
        spawn=spawn,
    )


def native_safety_why(f: Facts, native_tool: str) -> str:
    """Why a native call cannot safely carry long work without detaining its control session."""
    native = f.native
    assert native is not None
    if native.scopes and native_tool not in native.scopes:
        return "native.blocking=unknown for the caller's tool; name its qualified tool with --native-tool"
    if native.blocking != "no":
        return (
            f"native.blocking={native.blocking}: a blocking or unrecorded native call may not "
            "carry long work; use a detached process"
        )
    if native.blocking_status not in READABLE:
        return f"native.blocking=no is {native.blocking_status}, not known nonblocking"
    if native.background != "yes":
        return f"native.background={native.background}: no known background native route"
    if native.background_status not in READABLE:
        return f"native.background=yes is {native.background_status}, not a known background route"
    if native.status not in READABLE:
        return f"native call and its arguments are {native.status}, not a known safe route"
    argument = (f.spawn.get("native.background_arg") if f.spawn else None) or native.background_arg
    if argument == native.background_arg == "none" and native.background_arg_status in READABLE:
        return ""
    if (
        not argument
        or argument in ("unknown", "none")
        or native.arguments.get(argument) is not True
        or argument in native.unverified_args
    ):
        return "the native call has no effective background argument on record"
    return ""


def native_task_name(native: Native, worker: str, item: str) -> str:
    """Format the name argument using the recorded contract of the native tool."""
    limit = native.name_max_chars
    pattern = native.name_disallowed
    if native.name_separator is None and not (pattern or native.name_lowercase or limit):
        return f"{worker} worker {item}".strip()
    separator = "_" if native.name_separator is None else native.name_separator
    if pattern:
        separator = re.sub(pattern, "", separator)
    name = f"{worker}{separator}{item or 'worker'}"
    stem = name.lower() if native.name_lowercase else name
    if pattern:
        stem = re.sub(pattern, lambda _match: separator, stem)
    if name == stem and (not limit or len(stem) <= limit):
        return stem
    digest = content_digest(name, length=12)
    if pattern:
        digest = re.sub(pattern, "", digest)
    suffix = f"{separator}{digest}"
    if limit and limit <= len(suffix):
        return digest[:limit]
    room = limit - len(suffix) if limit else len(stem)
    return f"{stem[:room]}{suffix}"


def known(harness: str) -> bool:
    """Whether ddflow has a descriptor, or a table entry, for ``harness``."""
    return harnessreg.get(harness) is not None or harness in _table()


def load(harness: str, overrides: tuple[str, ...] = ()) -> Facts | None:
    """The facts for starting ``harness`` as a worker, or ``None`` (a plain manual brief).

    ``overrides`` are `harness.route.key=value` entries (the config knob is P-spawn.descriptor-config):
    every `[spawn]` value of the descriptor may be replaced, and an invalid one is refused."""
    over = harnessv2.parse_spawn_overrides(overrides).get(harness, {})
    h = harnessreg.get(harness)
    if h is not None and (got := _from_descriptor(h, over)) is not None:
        return got
    raw = _table().get(harness)
    return _from_table(harness, raw) if raw else None


def run_with(harness: str) -> str:
    """How ``harness`` runs a long command in the background, from its descriptor ("" if none)."""
    h = harnessreg.get(harness)
    o = h.orchestration if h else None
    return o.wait if o and not o.none else ""
