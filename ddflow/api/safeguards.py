"""The safeguard record kind, declared on the shared descriptor (D-safeguards).

Reached as ``ddflow record safeguard <verb>`` and the one ``ddflow_record`` MCP tool (a new
kind adds no tool; D-mcp-new-nouns). The ordinary verbs come from the contract (list, show,
add, edit, remove, search, revise, history, supersede, merge, split, restore); this module adds
what is the kind's own: the default trigger, the length cap, who may file which action, and
the "cannot enforce here" note on a blocking safeguard whose door cannot say no. The pure rules
are `core.safeguards`; the numbers are `[safeguards]`.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from importlib import import_module
from pathlib import Path
from typing import Any

from ..core import defs as D
from ..core import kindrules as KR
from ..core import outcome as O
from ..core import safeguards as S
from ..services import harnessreg as HR
from ..services import identity as ID
from ._base import _load
from .records import _kind as K
from .records import _verbs as V

NAME = "safeguard"


def _fields() -> tuple[K.FieldSpec, ...]:
    F = K.FieldSpec
    return (
        F("title", required=True, help="One line naming the safeguard."),
        F("text", default="", help="What the agent is told or held to: short, capped by [safeguards] max_text_chars."),
        F("trigger", help=f"The door it fires at: {', '.join(S.TRIGGERS)} or gate:<id>."),
        F("audience", type="array", default=(), help="Who it is for: agent:, role:, harness:, tier:, subagent: entries; empty is everyone."),
        F("action", choices=S.ACTIONS, default="inject", help="What it does at the door, weakest first."),
        F("params", type="array", default=(), help="key=value settings the action reads."),
        F("envelope_allowed_tools", type="array", default=(), help="Tools a subagent may use (empty: no limit)."),
        F("envelope_allowed_skills", type="array", default=(), help="Skills a subagent may use (empty: no limit)."),
        F("envelope_write_globs", type="array", default=(), help="Paths a subagent may write (empty: no limit)."),
        F("envelope_max_turns", type="integer", help="Most turns a subagent may take."),
        F("envelope_max_tokens", type="integer", help="Most tokens a subagent may spend."),
        F("envelope_max_spend", help="Most dollars a subagent may spend, e.g. 2.50."),
        F("non_waivable", type="boolean", default=False, help="True: not even the task's owner may waive it."),
        F("cites", type="array", default=(), help="Ids of the rule, decision and lesson it came from."),
        F("enforce_note", default="", help="Derived: why it cannot be enforced at its door, or empty."),
    )  # fmt: skip


def _rules() -> KR.KindRules:
    V = KR.Validator
    return KR.KindRules(
        validators=(
            V("trigger", pattern=S.TRIGGER_PATTERN, message=f"trigger is one of {', '.join(S.TRIGGERS)} or gate:<id>"),
            V("audience", pattern=S.AUDIENCE_PATTERN, message="audience entries are agent:, role:, harness:, tier: or subagent: then a name"),
            V("params", pattern=S.PARAM_PATTERN, message="params entries are key=value"),
            V("cites", pattern=S.CITE_PATTERN, message="cites entries are record ids"),
            V("envelope_max_turns", min=1),
            V("envelope_max_tokens", min=1),
            V("envelope_max_spend", pattern=S.SPEND_PATTERN, message="envelope_max_spend is a dollar amount such as 2.50"),
        ),
        stamp=1,
    )  # fmt: skip


def door_levels() -> dict[str, bool]:
    """Per harness: whether its tool-call door can refuse a call (the hook ladder's top rung)."""
    # not at the top: it brings most of the api, and a light start declares this kind too
    harness = import_module("ddflow.api.harness")
    return {h.id: harness.event_level(h, "pre_tool") == harness.NATIVE for h in HR.load()}


def _prepare(
    repo: Path, fields: Mapping[str, Any], whole: Mapping[str, Any], agent: str
) -> tuple[dict[str, Any], str]:
    """``fields`` with the default trigger and the enforcement note filled in, or why not.
    ``whole`` is the record as it would stand (the stored fields under ``fields``)."""
    config = _load(repo, agent)[1]
    out = dict(fields)
    merged = {**whole, **fields}
    if not merged.get("trigger"):
        out["trigger"] = merged["trigger"] = config.safeguards.default_trigger
    if why := S.text_problem(str(merged.get("text") or ""), config.safeguards.max_text_chars):
        return {}, why
    action = str(merged.get("action") or "inject")
    if ID.agent_marker(agent) and (
        why := S.agent_action_problem(action, config.safeguards.agent_actions)
    ):
        return {}, why
    out["enforce_note"] = S.enforcement_note(str(merged["trigger"]), action, door_levels())
    return out, ""


def _plain(kind: K.RecordKind) -> K.RecordKind:
    return dataclasses.replace(kind, ops={})


def _stored(repo: Path, kind: K.RecordKind, rid: str, agent: str) -> dict[str, Any]:
    out = V.record_show(repo, kind, rid, agent=agent)
    return dict(out.data.get("fields") or {}) if out.exit == O.OK else {}


def _add(
    repo: Path,
    kind: K.RecordKind,
    *,
    id: str,
    fields: Mapping[str, Any],
    answer: Any = None,
    agent: str = "",
) -> O.Outcome:
    stored, why = _prepare(repo, fields, {}, agent)
    if why:
        return O.failed("safeguard.add", why, record_kind=NAME, id=id)
    return V.record_add(repo, _plain(kind), id, stored, answer=answer, agent=agent)


def _edit(
    repo: Path, kind: K.RecordKind, *, id: str, fields: Mapping[str, Any], agent: str = ""
) -> O.Outcome:
    if not fields:
        return V.record_edit(repo, _plain(kind), id, fields, agent=agent)
    stored, why = _prepare(repo, fields, _stored(repo, kind, id, agent), agent)
    if why:
        return O.failed("safeguard.edit", why, record_kind=NAME, id=id)
    return V.record_edit(repo, _plain(kind), id, stored, agent=agent)


def _revise(
    repo: Path,
    kind: K.RecordKind,
    *,
    id: str,
    fields: Mapping[str, Any],
    reason: str,
    agent: str = "",
) -> O.Outcome:
    stored, why = _prepare(repo, fields, {}, agent)
    if why:
        return O.failed("safeguard.revise", why, record_kind=NAME, id=id)
    return V.record_revise(repo, _plain(kind), id, stored, reason=reason, agent=agent)


def build() -> K.RecordKind:
    D.add_kind(
        NAME,
        "a safeguard: a short control delivered at a door, with its trigger, audience, action and envelope",
    )
    return K.RecordKind(
        name=NAME,
        def_kind=NAME,
        summary="a safeguard: a short control delivered at a door (trigger, audience, action, envelope)",
        fields=_fields(),
        text=("text", "cites"),
        columns=("title", "trigger", "action"),
        filters=("trigger", "action", "audience", "non_waivable"),
        ops={"add": _add, "edit": _edit, "revise": _revise},
        weakening=S.weakening,
        operator_only=("ack",),
        rules=_rules(),
        surfaced=False,
        recall_hint="a safeguard filed for this work; its action says what the door does",
    )


def install() -> K.RecordKind:
    """Declare the kind (once; `api.records` calls this when it is imported)."""
    return K.KINDS.get(NAME) or K.declare(build())


def door_text(repo: Path, safeguards: list[Mapping[str, Any]], *, agent: str = "") -> str:
    """The text a door injects for ``safeguards`` (each a record's fields), cut to
    `[safeguards] door_max_chars` with the count of what was left out stated."""
    return S.door_text(safeguards, _load(repo, agent)[1].safeguards.door_max_chars)
