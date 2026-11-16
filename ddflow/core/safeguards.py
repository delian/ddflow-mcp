"""The safeguard record kind, as pure data and rules (D-safeguards, P-safeguards.model).

A safeguard is a short instruction or a control that ddflow puts in front of an agent at a
door (a session start, a claim, a dispatch, a gate, a tool call, a commit, a merge): its
``trigger``, who it is for (``audience``), what it does (``action``), the numbers it
carries (``params``) and the limits it sets a subagent (the ``envelope_*`` fields). It is its
own kind, not a rule with extra words: rules stay plain text.

This module holds the vocabulary and the checks that need no I/O: the trigger grammar, the
strictness order of the actions, whether a trigger can be enforced at a door, and whether an
edit weakens a safeguard. `api.safeguards` declares the kind and reads the config; nothing
here imports either.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

#: The doors ddflow itself owns: a refusal here is ddflow's own, on every agent.
DDFLOW_TRIGGERS = ("claim", "dispatch", "merge", "pre_commit")
#: Doors that ride an agent's hooks: the canonical hook event is the trigger's name.
HOOK_TRIGGERS = ("session_start", "pre_tool")
TRIGGERS = (*HOOK_TRIGGERS, *DDFLOW_TRIGGERS)
#: ``gate:<id>`` fires when the named gate starts.
GATE_PREFIX = "gate:"
#: The one regex a trigger must match (the kind's validator uses it too).
TRIGGER_PATTERN = r"^(" + "|".join(TRIGGERS) + r"|gate:[A-Za-z0-9_.-]+)$"

#: Weakest first: what a door does with the safeguard. ``refuse`` stops the act; ``cap``
#: stops it past a limit (the envelope's numbers); ``require_approval`` waits for the
#: operator; ``require_ack`` for the agent's acknowledgement; ``consult`` asks a reviewer or
#: a record; ``inject`` only puts the text in front of the agent.
ACTIONS = ("inject", "consult", "require_ack", "require_approval", "cap", "refuse")
#: The actions that STOP an act: they need a door that can say no.
BLOCKING = frozenset({"cap", "refuse"})

#: Who it is for: ``prefix:value``, the prefix one of these (an empty list is everyone).
AUDIENCE_PREFIXES = ("agent", "role", "harness", "tier", "subagent")
AUDIENCE_PATTERN = r"^(" + "|".join(AUDIENCE_PREFIXES) + r"):[^\s:][^\s]*$"
#: ``key=value``, as `params` entries are written.
PARAM_PATTERN = r"^[A-Za-z_][A-Za-z0-9_.-]*=.*$"
#: A record id of a rule, decision or lesson this safeguard came from.
CITE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"
#: A dollar amount, as `envelope_max_spend` is written.
SPEND_PATTERN = r"^\d+(\.\d{1,4})?$"

#: The envelope's list limits (narrower is stricter) and its numeric ones (lower is stricter).
ENVELOPE_LISTS = ("envelope_allowed_tools", "envelope_allowed_skills", "envelope_write_globs")
ENVELOPE_NUMBERS = ("envelope_max_turns", "envelope_max_tokens", "envelope_max_spend")

#: The note a blocking safeguard carries where its door cannot say no.
CANNOT_ENFORCE = "cannot enforce here"


def trigger_valid(trigger: str) -> bool:
    return re.fullmatch(TRIGGER_PATTERN.strip("^$"), trigger or "") is not None


def trigger_event(trigger: str) -> str:
    """The canonical hook event a trigger rides, or "" for a door ddflow owns."""
    return trigger if trigger in HOOK_TRIGGERS else ""


def strictness(action: str) -> int:
    """Rank of ``action``, higher is stricter; an unknown action ranks below them all."""
    return ACTIONS.index(action) if action in ACTIONS else -1


def enforcement_note(trigger: str, action: str, door_levels: Mapping[str, bool]) -> str:
    """Why a blocking safeguard cannot be enforced, or "" when it can (or is not blocking).

    ``door_levels`` maps each harness id to whether its ``pre_tool`` door can refuse a call
    (`api.harness`: a rung of NATIVE). A door ddflow owns refuses on every agent; a session
    start cannot be refused at all; a tool-call door refuses only where the harness lets a hook
    deny. A safeguard with a note is STORED, never treated as active where the note says so.
    """
    if action not in BLOCKING:
        return ""
    if trigger == "session_start":
        return f"{CANNOT_ENFORCE}: a session start cannot be {action}d; use inject or require_ack"
    if trigger == "pre_tool":
        lacking = sorted(h for h, can in door_levels.items() if not can)
        if lacking:
            return f"{CANNOT_ENFORCE}: no refusing pre_tool door on {', '.join(lacking)}"
    return ""


def active_on(fields: Mapping[str, Any], harness: str, door_levels: Mapping[str, bool]) -> bool:
    """Whether the safeguard may be treated as in force for ``harness``: a blocking one whose
    door cannot refuse there is not."""
    if fields.get("action") not in BLOCKING:
        return True
    trigger = str(fields.get("trigger") or "")
    if trigger == "session_start":
        return False
    return door_levels.get(harness, False) if trigger == "pre_tool" else True


def _loosened(name: str, before: Any, after: Any) -> bool:
    if name in ENVELOPE_LISTS:
        # a list limit: dropping it (empty) or adding an entry lets the subagent do more
        return bool(before) and (not after or bool(set(after) - set(before)))
    if before in (None, "") or before == 0:
        return False  # it was no limit
    if after in (None, ""):
        return True
    try:
        return float(after) > float(before)
    except (TypeError, ValueError):
        return False


def weakening(before: Mapping[str, Any], after: Mapping[str, Any]) -> str:
    """Why ``after`` is weaker than ``before`` (an agent's edit is held for the operator's
    acknowledgement), or "". An empty ``after`` is a removal."""
    if not after:
        if before.get("non_waivable"):
            return "a non-waivable safeguard was removed"
        return f"the {before.get('action', 'safeguard')} safeguard was removed"
    why: list[str] = []
    old, new = str(before.get("action") or ""), str(after.get("action") or "")
    if strictness(new) < strictness(old):
        why.append(f"action {old} -> {new}")
    if before.get("non_waivable") and not after.get("non_waivable"):
        why.append("no longer non-waivable")
    why += [
        f"{n.removeprefix('envelope_')} widened"
        for n in (*ENVELOPE_LISTS, *ENVELOPE_NUMBERS)
        if _loosened(n, before.get(n), after.get(n))
    ]
    if before.get("trigger") != after.get("trigger") and before.get("action") in BLOCKING:
        why.append(f"trigger {before.get('trigger')} -> {after.get('trigger')}")
    return "weakened: " + "; ".join(why) if why else ""


def agent_action_problem(action: str, allowed: Iterable[str]) -> str:
    """Why an AGENT may not file a safeguard with ``action``, or "": only the actions the
    project allows an agent (`[safeguards] agent_actions`); the operator files any."""
    allowed = tuple(allowed)
    if action in allowed:
        return ""
    return (
        f"an agent may file only {', '.join(allowed) or 'no'} safeguards, not {action!r}; "
        "ask the operator (or `[safeguards] agent_actions`)"
    )


def text_problem(text: str, limit: int) -> str:
    """Why ``text`` is too long for a safeguard, or ""."""
    if len(text) > limit:
        return (
            f"text is {len(text)} characters; a safeguard is short, at most {limit} "
            "(`[safeguards] max_text_chars`); put the detail in the rule it cites"
        )
    return ""


def door_text(safeguards: Iterable[Mapping[str, Any]], limit: int) -> str:
    """One line per safeguard (``title: text``), whole lines only, in at most ``limit``
    characters; what does not fit is counted in a closing line, never dropped silently."""
    lines = [
        f"- {g.get('title', '')}: {g.get('text', '')}".rstrip(": ").rstrip() for g in safeguards
    ]
    kept: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > limit:
            break
        kept.append(line)
        used += len(line) + 1
    if len(kept) < len(lines):
        kept.append(f"({len(lines) - len(kept)} more safeguard(s) cut at {limit} characters)")
    return "\n".join(kept)
