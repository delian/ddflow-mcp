"""The hook entry point's two translation halves: payload normalizers and output emitters.

Every coding agent that can run a command hook calls ddflow the same way
(``ddflow hooks run <event> --harness <id>``) and speaks its own dialect on both sides of
that call. This module is the dialect, nothing else:

* a **normalizer** reads the agent's stdin JSON into one `HookPayload` (the canonical
  event, the session id, the prompt text, the start source, the model, the working
  directory), whatever the agent calls those fields;
* an **emitter** shapes what ddflow wants the agent to see -- the session brief, say --
  into what that agent's hook contract accepts: plain stdout text, `additionalContext`
  JSON, Cursor's `additional_context`, Cline's `contextModification`, or nothing at all.

What happens BETWEEN them -- the handler for each canonical event -- lives with the
operations it calls (`api.setup`), because a service may not import the API above it.

The names a descriptor gives (`[hooks] fields`, `emitter`) are the stdin field map and the
emit variant the hook core resolves; `tests/test_hook_core.py` pins that every command-hook
descriptor resolves.

Two properties are load-bearing:

* **Nothing here raises.** A hook that fails blocks, in some agents, the very turn it
  observes (Claude and Codex treat exit 2 as a block; Copilot's preToolUse fails closed).
  A payload that is not JSON, not an object or missing every field normalizes to an
  empty `HookPayload`, and the handler decides what an empty payload means.
* **An emitter only injects where the descriptor says the agent honours it.** Copilot CLI
  drops a prompt hook's output; Grok Build discards SessionStart's. Printing context there
  would be a silent no-op at best, so the emitter prints the agent's neutral reply instead.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import harnessreg

CANONICAL = harnessreg.CANONICAL_EVENTS


@dataclass(frozen=True)
class HookPayload:
    """One hook firing, in ddflow's words."""

    event: str  #: a canonical event
    harness: str  #: the descriptor id the call named
    session_id: str = ""
    prompt: str | None = None  #: the operator's prompt; None when the payload carried none
    source: str = ""  #: SessionStart's startup|resume|clear|compact; "" when not stated
    model: str = ""
    cwd: str = ""
    tool: str = ""  #: the tool name on a tool event
    #: the tool call's argument object (`[hooks.fields] args`); {} when it is present and empty,
    #: None when no declared path holds one (the lane check then reads the legacy keys)
    args: dict[str, Any] | None = None
    command: str = ""  #: the shell command in `args` (`[hooks.fields] command`)
    #: the parsed stdin, for a handler that needs more
    raw: dict[str, Any] = field(default_factory=dict)
    malformed: bool = False  #: stdin was present but not a JSON object


@dataclass(frozen=True)
class FieldMap:
    """Where one dialect keeps each fact: dotted paths (`a.b.0`), first non-empty wins."""

    session: tuple[str, ...] = ("session_id",)
    prompt: tuple[str, ...] = ()
    source: tuple[str, ...] = ("source",)
    model: tuple[str, ...] = ()
    cwd: tuple[str, ...] = ("cwd",)
    tool: tuple[str, ...] = ()
    args: tuple[str, ...] = ()  #: the argument object of a tool call (object or JSON string)
    command: tuple[str, ...] = ("command",)  #: keys of that object holding a shell command


#: The ``[hooks.fields]`` fact names the field map covers (one definition, cheap import).
FIELDS = harnessreg.HOOK_FIELDS

#: Claude's dialect, which Codex, VS Code and Goose share. Session id falls back to
#: `conversation_id` because that is what the first prompt hook accepted (Cursor sends it).
#: This is the fallback for any style that declares no `[hooks.fields]` table.
_DEFAULT = FieldMap(
    session=("session_id", "conversation_id"),
    prompt=("prompt",),
    model=("model",),
    tool=("tool_name",),
)


def fieldmap(fields: dict[str, tuple[str, ...]] | None) -> FieldMap:
    """The ``FieldMap`` for a ``[hooks.fields]`` table; the default dialect when there is none.

    A fact the table leaves out keeps ``FieldMap``'s own default, exactly as the emitted
    data declares it; an empty or absent table is the common Claude-shaped fallback.
    """
    if not fields:
        return _DEFAULT
    empty = FieldMap()
    return FieldMap(**{name: fields.get(name, getattr(empty, name)) for name in FIELDS})


def normalize(normalizer: FieldMap, event: str, harness: str, stdin: str) -> HookPayload:
    """Read ``stdin`` in the ``normalizer`` dialect. An empty field map reads the default
    (Claude's), which is the most common shape; the registry test keeps that unreachable
    for a shipped descriptor."""
    raw = parse_stdin(stdin)
    malformed = bool(stdin.strip()) and not raw and not _is_empty_object(stdin)
    fm = normalizer
    prompt = _first_text(raw, fm.prompt)
    args = _first_object(raw, fm.args)
    # A `prompt` that is present but not text (a malformed hook) is "no prompt", as before.
    return HookPayload(
        event=event,
        harness=harness,
        session_id=_first_text(raw, fm.session) or "",
        prompt=prompt,
        source=_first_text(raw, fm.source) or "",
        model=_first_text(raw, fm.model) or "",
        cwd=_first_text(raw, fm.cwd) or "",
        tool=_first_text(raw, fm.tool) or "",
        args=args,
        command=_first_text(args or {}, fm.command) or "",
        raw=raw,
        malformed=malformed,
    )


def _dig(raw: Any, path: str) -> Any:
    cur = raw
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def _first_text(raw: dict[str, Any], paths: tuple[str, ...]) -> str | None:
    """The first path holding a non-empty string; None when none does."""
    for p in paths:
        v = _dig(raw, p)
        if isinstance(v, str) and v:
            return v
    return None


def _first_object(raw: dict[str, Any], paths: tuple[str, ...]) -> dict[str, Any] | None:
    """The first path holding an object, or a JSON string of one; None when none does."""
    for p in paths:
        v = _dig(raw, p)
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except (ValueError, RecursionError):
                continue
        if isinstance(v, dict):
            return v
    return None


def parse_stdin(stdin: str) -> dict[str, Any]:
    """The hook's stdin as an object; ``{}`` for empty, invalid or non-object input."""
    try:
        data = json.loads(stdin) if stdin.strip() else {}
    except (ValueError, RecursionError):  # deeply nested input is a RecursionError
        return {}
    return data if isinstance(data, dict) else {}


def _is_empty_object(stdin: str) -> bool:
    try:
        return json.loads(stdin) == {}
    except (ValueError, RecursionError):
        return False


# --- emitters --------------------------------------------------------------------------

#: An emitter: (canonical event, the context ddflow wants shown or "", whether this agent
#: honours injection at this event, the agent's OWN name for the event) -> the exact stdout
#: text. The exit code is always 0.
Emitter = Callable[[str, str, bool, str], str]


def _plain(event: str, text: str, inject: bool, native: str) -> str:
    """Stdout IS the context (Claude Code, Codex): print it, or nothing."""
    return text if inject and text else ""


def _json_context(event: str, text: str, inject: bool, native: str) -> str:
    """`hookSpecificOutput.additionalContext` (Gemini, VS Code): JSON only, `{}` when silent."""
    if not (inject and text):
        return "{}"
    # The reply names the event that fired, in the AGENT's vocabulary (Gemini's prompt event is
    # BeforeAgent, not UserPromptSubmit), as the descriptor's event map gives it.
    return json.dumps(
        {"hookSpecificOutput": {"hookEventName": native or event, "additionalContext": text}}
    )


def _copilot(event: str, text: str, inject: bool, native: str) -> str:
    return json.dumps({"additionalContext": text}) if inject and text else ""


def _cursor(event: str, text: str, inject: bool, native: str) -> str:
    return json.dumps({"additional_context": text}) if inject and text else "{}"


def _cline(event: str, text: str, inject: bool, native: str) -> str:
    return json.dumps({"contextModification": text}) if inject and text else "{}"


def _antigravity(event: str, text: str, inject: bool, native: str) -> str:
    # PreInvocation's `injectSteps` entry shape is NOT VERIFIED (docs/RESEARCH.md R-hx), so
    # this emitter stays silent until a recorded fixture shows it: `{}` is a no-op reply.
    return "{}"


def _silent(event: str, text: str, inject: bool, native: str) -> str:
    """Agents whose hook output cannot reach the model (Windsurf Cascade) or is unverified."""
    return ""


#: The emit variants: what a hook prints, one name per shape, with the function that prints it.
#: A descriptor says ``[hooks] emitter = "plain"``; ``services/engines/emit`` re-exports this.
EMIT_VARIANTS: dict[str, Emitter] = {
    "plain": _plain,
    "json_context": _json_context,
    "additional_context": _copilot,
    "additional_context_snake": _cursor,
    "context_modification": _cline,
    "empty_json": _antigravity,
    "silent": _silent,
    # The same context shapes under a name of their own, where only the deny reply differs
    # (`DENY_REPLIES`).
    "plain_deny_decision": _plain,
    "silent_deny_block": _silent,
}


@dataclass(frozen=True)
class Plan:
    """What `hooks run` needs to know about a harness before it does anything."""

    harness: str
    normalizer: FieldMap  #: the stdin field map (`[hooks.fields]`, resolved by the hook core)
    emitter: str  #: the emit VARIANT this harness prints (`[hooks] emitter`)
    inject: tuple[str, ...]
    events: dict[str, str] = field(default_factory=dict)  #: canonical event -> the agent's name
    deny: str = ""  #: the deny dialect (`[hooks] deny`); empty: the emit variant's own
    shell_tools: tuple[str, ...] = ()  #: `[hooks] shell_tools`
    write_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)  #: `[hooks.write_paths]`
    read_tools: tuple[str, ...] = ()  #: `[hooks] read_tools`

    @property
    def deny_dialect(self) -> str:
        return self.deny or self.emitter


def plan_for(harness: str) -> Plan | None:
    """The field map, emit variant and injection events for ``harness``; None when ddflow has no
    descriptor for it (an unknown id, no hooks section) or its hooks declare no payload
    dialect (``none``). A plugin-style hook declares an emitter too, so its ``pre_tool`` door
    reaches the same entry point as a command-hook's."""
    h = harnessreg.get(harness)
    if h is None or h.hooks is None:
        return None
    if h.hooks.style not in harnessreg.COMMAND_HOOK_STYLES and h.hooks.style != "plugin":
        return None
    if not h.hooks.emitter:
        return None
    return Plan(
        harness,
        fieldmap(h.hooks.fields),
        h.hooks.emitter,
        h.hooks.inject,
        dict(h.hooks.events),
        h.hooks.deny,
        h.hooks.shell_tools,
        dict(h.hooks.write_paths),
        h.hooks.read_tools,
    )


def emit(plan: Plan, event: str, text: str) -> str:
    """The stdout for ``event`` under ``plan``: ``text`` shaped for the agent, or its neutral reply."""
    fn = EMIT_VARIANTS.get(plan.emitter, _silent)
    return fn(event, text, event in plan.inject, plan.events.get(event, ""))


# --- deny replies ----------------------------------------------------------------------

#: A deny reply: (the agent's own name for the pre-tool event, the reason) -> the object to
#: print on stdout, with exit 0.
Deny = Callable[[str, str], dict[str, Any]]


def _deny_hook_specific(native: str, reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": native,
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _deny_permission(native: str, reason: str) -> dict[str, Any]:
    return {"permissionDecision": "deny", "permissionDecisionReason": reason}


def _deny_decision(native: str, reason: str) -> dict[str, Any]:
    return {"decision": "deny", "reason": reason}


def _deny_block(native: str, reason: str) -> dict[str, Any]:
    return {"decision": "block", "reason": reason}


def _deny_cursor(native: str, reason: str) -> dict[str, Any]:
    return {"permission": "deny", "user_message": reason, "agent_message": reason}


def _deny_cancel(native: str, reason: str) -> dict[str, Any]:
    """Cline's SDK hooks: `cancel` stops the pending tool call, `errorMessage` goes to the agent."""
    return {"cancel": True, "errorMessage": reason}


def _deny_exit_code(native: str, reason: str) -> dict[str, Any]:
    """A dialect that answers by exit code, not stdout: no reply object (`emit_deny` prints
    nothing, the reason goes to stderr, `deny_exit_code` names the exit)."""
    return {}


def _deny_json_context(native: str, reason: str) -> dict[str, Any]:
    """The JSON-context agents: Gemini and Tabnine document `decision`, VS Code the nested
    `hookSpecificOutput`. One reply carries both; that either ignores the other's keys is NOT
    verified."""
    return {**_deny_decision(native, reason), **_deny_hook_specific(native, reason)}


#: The deny reply of each dialect: an emit variant's name, or the name a descriptor gives in
#: `[hooks] deny` (which wins; "none" or a name not here: ddflow cannot enforce). Each shape is read from vendor hook documentation (the descriptor's
#: `[facts."hooks.emitter"]`); a documented reply is not an observed refusal.
DENY_REPLIES: dict[str, Deny] = {
    "plain": _deny_hook_specific,
    "plain_deny_decision": _deny_decision,
    "json_context": _deny_json_context,
    "silent_deny_block": _deny_block,
    "additional_context": _deny_permission,
    "additional_context_snake": _deny_cursor,
    "decision_deny": _deny_decision,
    "decision_block": _deny_block,
    "cancel": _deny_cancel,
    "exit2": _deny_exit_code,
}

#: The deny dialects that refuse by exit code (the value), with an empty stdout.
DENY_EXIT_CODES: dict[str, int] = {"exit2": 2}

#: The variants `harness list` reports as a native pre-tool door. Deliberately narrower than
#: `DENY_REPLIES`: the other replies are documented only, and the table claims no blocking that
#: was not shown.
DENY_EMITTERS = frozenset({"plain"})


def native_door(emitter: str, facts: dict[str, Any]) -> bool:
    """Whether a deny of this dialect is reported as a native door (the ladder, and the
    recorded refusal): the variant is one, and the descriptor does not mark its reply
    unverified (`[facts."hooks.emitter"]`)."""
    return emitter in DENY_EMITTERS and facts.get("hooks.emitter", {}).get("s") != "unverified"


def emit_deny(plan: Plan, event: str, reason: str) -> str | None:
    """The stdout that asks the agent to refuse the tool call it is about to run, with
    ``reason``; None when this agent's hook dialect has no such reply (ddflow then cannot
    enforce, and says so on stderr rather than pretend)."""
    reply = DENY_REPLIES.get(plan.deny_dialect)
    if reply is None:
        return None
    if plan.deny_dialect in DENY_EXIT_CODES:
        return ""
    return json.dumps(reply(plan.events.get(event) or "PreToolUse", reason))


def deny_exit_code(plan: Plan) -> int:
    """The exit code a refusal must end with under ``plan``'s dialect: 2 for an exit-code
    dialect, 0 for one that answers on stdout (and for a hook that is not refusing)."""
    return DENY_EXIT_CODES.get(plan.deny_dialect, 0)
