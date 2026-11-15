"""What is known about starting one harness as a worker: the descriptor first, else the shipped table.

A harness descriptor with a `[headless]` section (argv, model flag, autonomy profile) is read as it
is. One without is looked up in `templates/spawn_facts.toml`, which cites where each fact was read.
A harness in neither has no facts: `load` returns ``None`` and the plan falls to a printed brief,
it never guesses a flag (r-agent-parity: a fact nobody read is unverified).
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field
from functools import cache
from typing import Any

from ...adapters.toml import DEFAULT as TOML
from ...infra import paths
from .. import harnessreg

DATA = "spawn_facts.toml"
#: The placeholders an argv template may carry; every other word is literal.
BINARY, BRIEF = "{binary}", "{brief}"


@dataclass(frozen=True)
class Native:
    """The caller's own subagent call, printed and never made by ddflow."""

    tool: str
    arguments: dict[str, Any]
    status: str
    source: str
    unverified_args: tuple[str, ...] = ()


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
    budget_flag: str = ""
    cwd_flag: str = ""  #: "" = the worker runs in the process's own cwd
    permissions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    permission_notes: dict[str, str] = field(default_factory=dict)
    native: Native | None = None
    unverified: tuple[str, ...] = ()


@cache
def _table() -> dict[str, Any]:
    return TOML.read(paths.package_dir() / "templates" / DATA).get("harness", {})


def _native(raw: dict[str, Any] | None) -> Native | None:
    if not raw:
        return None
    return Native(
        tool=raw["tool"],
        arguments=dict(raw.get("arguments", {})),
        status=raw.get("status", "unverified"),
        source=raw.get("source", ""),
        unverified_args=tuple(raw.get("unverified_args", ())),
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
    if BRIEF not in argv:
        argv.append(BRIEF)  # `grok -p <brief>`: the prompt follows the command the descriptor gives
    if hl.output_flag and hl.output_format:
        argv += [hl.output_flag, hl.output_format]
    return argv


def _descriptor_permissions(h: Any) -> dict[str, tuple[str, ...]]:
    profiles = h.autonomy.profiles if h.autonomy and not h.autonomy.none else {}
    return {pid: tuple(shlex.split(flags)) for pid, flags in profiles.items()}


def _from_descriptor(h: Any) -> Facts | None:
    """A descriptor's `[headless]` facts, topped up from the table where it has no field."""
    hl = h.headless
    if hl is None or hl.none or not hl.argv:
        return None
    raw = _table().get(h.id)
    tab = _from_table(h.id, raw) if raw else _NONE
    got = h.facts.get("headless.argv", {})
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
        effort_flag=hl.effort_flag or tab.effort_flag,
        effort_values=tab.effort_values,
        budget_flag=tab.budget_flag,
        cwd_flag=tab.cwd_flag,
        permissions=_descriptor_permissions(h) or dict(tab.permissions),
        permission_notes=dict(tab.permission_notes),
        native=tab.native,
        unverified=(*tab.unverified, *no_budget, *table_status, *((note,) if stream else ())),
    )


def known(harness: str) -> bool:
    """Whether ddflow has a descriptor, or a table entry, for ``harness``."""
    return harnessreg.get(harness) is not None or harness in _table()


def load(harness: str) -> Facts | None:
    """The facts for starting ``harness`` as a worker, or ``None`` (a plain manual brief)."""
    h = harnessreg.get(harness)
    if h is not None and (got := _from_descriptor(h)) is not None:
        return got
    raw = _table().get(harness)
    return _from_table(harness, raw) if raw else None


def run_with(harness: str) -> str:
    """How ``harness`` runs a long command in the background, from its descriptor ("" if none)."""
    h = harnessreg.get(harness)
    o = h.orchestration if h else None
    return o.wait if o and not o.none else ""
