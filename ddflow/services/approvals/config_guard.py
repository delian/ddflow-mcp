"""The guards of a config write that are about WHO may change a setting.

Both judge the RESULT of an edit against the file before it, as parsed TOML, never the names
of the keys the edit spelled: a table value, an inline table, a dotted key or a block all
parse to the same data (bug Ba025244a8a).

`problem` holds for every tool write and reads no identity: the typed-chat opt-in
(D-RA-T3-chat) and a gate's `human` flag, which the operator changes by editing the file.
`agent_problem` holds for an agent's write that carries no person's approval."""

from __future__ import annotations

from typing import Any

from ...config import RENAMED

ON = "accept_chat_for_t3"
FORBID = "forbid_chat_for_t3"

#: Settings whose own documentation says an agent may not change them without a person.
APPROVAL_SENSITIVE_KEYS = (
    "approvals.auto_approve_after_retries",
    "approvals.policy",
    "approvals.policy_max_uses",
    "approvals.policy_pin_recipes",
    "approvals.policy_unavailable_runs",
    "approvals.require_approval",
    "approvals.standing_verbs",
    "approvals.standing_window_s",
    "merge.require_gates",
    "merge.when_main_red",
    "premerge.enabled",
)
FORBIDDEN_COMMANDS = "hooks.forbidden_commands"

_ABSENT = object()


def _held(data: dict[str, Any], knob: str) -> bool:
    return bool((data.get("approvals") or {}).get(knob))


def _value(data: dict[str, Any], key: str) -> object:
    """What ``data`` says for ``key``, under its current name or an old one (D-compat: a
    write moves an old key to the new one, which changes nothing)."""
    for name in (key, *(old for old, (new, _s, _r) in RENAMED.items() if new == key)):
        section, _, knob = name.partition(".")
        table = data.get(section)
        if isinstance(table, dict) and knob in table:
            return table[knob]
    return _ABSENT


def _gate_field(data: dict[str, Any], field: str) -> dict[str, object]:
    """``{gate id: value}`` of every `[gate.<id>]` table that sets ``field``."""
    gates = data.get("gate")
    if not isinstance(gates, dict):
        return {}
    return {
        gid: spec[field] for gid, spec in gates.items() if isinstance(spec, dict) and field in spec
    }


def problem(prev: dict[str, Any], now: dict[str, Any]) -> str:
    """Why this edit may not be written by a tool, or ""."""
    if _held(now, ON) and not _held(prev, ON):
        return (
            f"[approvals].{ON} lets a typed chat answer approve a tier-3 act: no tool writes it. "
            "The operator sets it by editing .ddflow/local/config.toml on the host (it counts "
            "only there). It cannot be enabled remotely the first time."
        )
    if _held(prev, FORBID) and not _held(now, FORBID):
        return (
            f"[approvals].{FORBID} only tightens: no tool lifts it. The operator edits the file "
            "that sets it."
        )
    was, human = _gate_field(prev, "human"), _gate_field(now, "human")
    # A `human` that goes away, or that the edit sets to anything but true: the same two
    # things the by-name and appended-text guards refuse.
    if lost := sorted(
        f"gate.{gid}.human"
        for gid in {*was, *human}
        if human.get(gid, _ABSENT) != was.get(gid, _ABSENT)
        and human.get(gid) is not True
        and (gid in human or was[gid])
    ):
        return (
            f"refusing to clear {', '.join(lost)}: whether a gate is a human checkpoint is the "
            "operator's decision. The operator edits the file that declares it."
        )
    return ""


def agent_problem(prev: dict[str, Any], now: dict[str, Any]) -> str:
    """Why an AGENT may not turn ``prev`` into ``now`` without a person's approval, or ""."""
    if changed := [k for k in APPROVAL_SENSITIVE_KEYS if _value(prev, k) != _value(now, k)]:
        return (
            f"refusing agent config edit of {', '.join(changed)}: these settings need a "
            "person's approval; re-run with `--approval request`, then spend the answered ID."
        )
    was, is_now = _gate_field(prev, "command"), _gate_field(now, "command")
    if gates := sorted(
        f"gate.{gid}.command"
        for gid in {*was, *is_now}
        if was.get(gid, _ABSENT) != is_now.get(gid, _ABSENT)
    ):
        return (
            f"refusing agent gate command edit of {', '.join(gates)}: "
            "gate commands need a person's approval."
        )
    if _value(prev, FORBIDDEN_COMMANDS) != _value(now, FORBIDDEN_COMMANDS):
        return (
            f"refusing agent edit of {FORBIDDEN_COMMANDS}: weakening the command guard "
            "needs a person's approval."
        )
    return ""
