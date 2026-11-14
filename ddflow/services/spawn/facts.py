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


def _from_descriptor(h: Any) -> Facts | None:
    hl = h.headless
    if hl is None or hl.none or not hl.argv:
        return None
    argv = list(hl.argv)
    if BRIEF not in argv:
        argv.append(BRIEF)  # `grok -p <brief>`: the prompt follows the command the descriptor gives
    perms: dict[str, tuple[str, ...]] = {}
    for pid, flags in (h.autonomy.profiles if h.autonomy and not h.autonomy.none else {}).items():
        perms[pid] = tuple(shlex.split(flags))
    got = h.facts.get("headless.argv", {})
    table = _table().get(h.id, {})  # a table entry still supplies what the descriptor lacks
    return Facts(
        harness=h.id,
        binary=argv[0] if argv[0] != BINARY else table.get("binary", h.id),
        argv=tuple(argv),
        status=got.get("s", "unverified"),
        source=got.get("src", f"descriptor {h.id} [headless]"),
        where="descriptor",
        model_flag=hl.model_flag,
        effort_flag=hl.effort_flag,
        permissions=perms,
        native=_native(table.get("native")),
        unverified=(
            ("the descriptor names no budget flag: a cost cap is not enforced by the process",)
        ),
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
