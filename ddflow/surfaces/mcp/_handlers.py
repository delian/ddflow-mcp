"""The `METHODS` dispatch half of `ddflow.surfaces.mcp.Server` (`_Handlers`).

Every JSON-RPC method handler (`tools/list`, `tools/call`, `resources/*`, `prompts/*`,
`ping`), the argument checking, identity declaration and the answer assembly
(`_call_api`). `Server` inherits it, exactly as `infra.log.EventLog` inherits its
`_GuardMixin` and `_ReadMixin` halves.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar

from ddflow.core import agentname as AN
from ddflow.core.outcome import NOTHING, OK, REFUSED, declared_exit, exit_for
from ddflow.core.redact import PRIVATE_LEFT_OUT, noting_private

from ...adapters import mcp as MCP
from ...api.harness import HR
from ...infra import harness_identity
from .. import mcp_codeskew as _codeskew
from .. import mcp_next as _NEXT
from .. import mcp_protocol as protocol
from .. import mcp_tasks as _TASKS
from .. import mcp_upgrade as _upgrade
from .. import registry as _REGISTRY
from ..mcp_protocol import err as _err
from ..mcp_protocol import ok as _ok
from ..tools import TOOLS
from ..tools import family_schema as _FAMILIES
from ..tools import profiles as _PROFILES
from ..tools._common import _api
from ..tools.aliases import alias_for as _alias_for
from ..tools.tiers import tier_note, tier_tools
from ._core import (
    _FIRST_CALL_TRIES,
    _STALE_CHECK_EVERY_S,
    ALLOW_OLDER,
    RESOURCE_BY_URI,
    RESOURCES,
    _default_agent,
    _modern_identify_note,
    _surf,
    busy_after_s,
)
from ._instructions import _obligation_footer
from ._reply import (
    _bounds,
    _finish_list_read,
    _outcome_result,
    _properties,
    _resolve_call,
    _result_declaration,
    _schema,
    _text,
    deprecation_note,
)


@dataclass
class _Call:
    """What one checked `tools/call` carries from `_m_tools_call` to `_call_api`."""

    name: str
    spec: dict[str, Any]
    args: dict[str, Any]
    agent: str
    per_call: str
    params: dict[str, Any]
    modern: bool
    allow_older: Any
    retired: dict[str, str]
    used: Any
    warning: str = ""


def _member_reply(mid: Any, call: _Call, out: dict[str, Any]) -> dict[str, Any]:
    """Attach an ignored-argument warning to success, empty and failure replies alike."""
    if call.warning:
        out.setdefault("content", []).append({"type": "text", "text": call.warning})
    return _ok(mid, out)


def _say_left_out(reply: dict[str, Any]) -> dict[str, Any]:
    """Tell a caller whose text lost a `<private>` span, last and in every reply shape, unless the
    body counts the spans itself (`private_spans`)."""
    content = reply["result"]["content"]
    if not any('"private_spans":' in c.get("text", "") for c in content):
        content.append({"type": "text", "text": f"note: {PRIVATE_LEFT_OUT}"})
    return reply


class _Handlers:
    """The JSON-RPC method handlers `_METHODS` dispatches to; `Server` inherits them."""

    def _m_initialize(self, msg: dict[str, Any], modern: bool) -> dict[str, Any] | None:
        params = msg.get("params") or {}
        want = params.get("protocolVersion", "")
        self.protocol = protocol.legacy_version(want)
        self._learn_client(msg)
        return _ok(
            msg.get("id"),
            protocol.initialize_result(self.protocol, self._handshake_text()),
        )

    def _learn_client(self, msg: dict[str, Any]) -> None:
        """Take the client's name and capabilities from `msg` (`initialize`, or the `_meta` of
        a modern request), record them once, and settle an `auto` tier by the name."""
        info, caps = protocol.client_of(msg)
        if self._client_learned and (
            not info or (info, caps) == (self.client_info, self.client_caps)
        ):
            return
        self.client_info, self.client_caps = info, caps
        self._client_learned = True
        # a label for lifecycle detection: a file or lock trouble never fails a handshake
        with contextlib.suppress(OSError, ValueError, TypeError, AttributeError, LookupError):
            _surf().record_client(self.repo, info, caps)
        if self._tier_auto:
            budget, limits = _surf().profile_inputs(self.repo, self.client_info)
            self.tier = _PROFILES.settle(
                _PROFILES.AUTO, str(self.client_info.get("name", "")), budget=budget, limits=limits
            )

    def offers(self, capability: str) -> bool:
        """Did the client declare `capability` (roots, elicitation, sampling)?"""
        return capability in self.client_caps

    def can_elicit(self) -> bool:
        return protocol.elicits(self.client_caps)

    def ask_operator(self, method: str, params: dict[str, Any], question: str):
        """An elicitation asking the operator `question`, as the `InputRequiredResult` answering
        a modern `method` request, where the client offers elicitation; None where it does not
        (a legacy connection, or a client without it): the caller then says the question in its
        reply text, the instruction-text fallback."""
        meta = params.get("_meta")
        if not (isinstance(meta, dict) and protocol.META_VERSION in meta and self.can_elicit()):
            return None
        ask = {
            "method": "elicitation/create",
            "params": {
                "mode": "form",
                "message": question,
                "requestedSchema": {"type": "object", "properties": {}},
            },
        }
        return protocol.input_required(method, params, {"operator": ask})

    def _m_silent(self, msg: dict[str, Any], modern: bool) -> dict[str, Any] | None:
        """`notifications/initialized` and `notifications/cancelled`: nothing is answered."""
        return None

    def _m_ping(self, msg: dict[str, Any], modern: bool) -> dict[str, Any] | None:
        return _ok(msg.get("id"), {})

    def _m_tools_list(self, msg: dict[str, Any], modern: bool) -> dict[str, Any] | None:
        advertised = tier_tools(self.tier, self.rare)
        tools = [
            {
                "name": n,
                "description": s["description"],
                "inputSchema": _schema(s),
                **(_result_declaration(n, s) if self._structured(modern) else {}),
            }
            for n, s in sorted(TOOLS.items())
            if n in advertised
        ]
        if self.tier in _PROFILES.PROFILES:  # the family tools are not in `TOOLS`
            tools = sorted(
                (*tools, *_PROFILES.family_entries(self.tier, self.rare)), key=lambda t: t["name"]
            )
        return _ok(msg.get("id"), {"tools": tools})

    def _resolve(self, asked: str, args: dict[str, Any]):
        """``(routed, name, spec, args, used, clash)`` for a call to ``asked``.

        A family call (`ddflow_gate action=record`) is its member's call: routed here, so
        everything after sees the member; `route` has already refused a missing action, a
        missing required argument or an unknown one, each naming the action (MTD-family-route)
        -- ``routed`` is then that refusal, a string. An old tool name the profile does not list
        is said once per session to be the family action that replaces it (D-compat;
        MTD-aliases)."""
        routed = _FAMILIES.route(asked, args)
        if isinstance(routed, str):
            return routed, asked, None, args, [], ""
        name, spec, args, used, clash = _resolve_call(
            *((routed.tool, routed.args) if routed else (asked, args))
        )
        listed = _PROFILES.direct_tools(self.tier) if self.tier in _PROFILES.PROFILES else None
        if spec is not None and not routed and listed is not None and name not in listed:
            if alias := _alias_for(name):
                used = [*used, alias]
        return routed, name, spec, args, used, clash

    def _m_tools_call(self, msg: dict[str, Any], modern: bool) -> dict[str, Any] | None:
        """`tools/call`: check the call (`_check_call`), then identify or run the tool."""
        mid = msg.get("id")
        params = msg.get("params") or {}
        args = params.get("arguments") or {}
        args, allow_older = self._split_allow_older(args)
        routed, name, spec, args, used, clash = self._resolve(params.get("name", ""), args)
        if isinstance(routed, str):
            return _ok(mid, _text(routed, error=True))
        # A routed call was checked by `route` (one rule, on the family's names); only an argument
        # given under both its current and an old spelling is left to say here.
        problem = (
            (f"{routed.display}: bad arguments: {clash}" if clash else "")
            if routed
            else self._check_call(name, spec, args, clash)
        )
        if problem:
            return _ok(mid, _text(problem, error=True))
        # An argument kept only for callers of an older release: dropped here, so no api
        # lambda sees it, and said once in the reply (`deprecation_note`).
        args, retired = self._split_retired(spec, args)
        task_mode = _TASKS.mode_of(self, msg) if modern else ""
        args = _TASKS.mark_args(task_mode, args)
        # The per-call identity, stripped BEFORE the tool sees its arguments so no
        # api lambda has to know it exists. Validated with the same rule as a
        # declaration: it becomes a log shard filename either way.
        agent, per_call, args, bad = self._caller(params, args, modern)
        if bad:
            return _ok(mid, _text(bad, error=True))
        # A per-call name (`as_agent`, or a `_meta` agent) is the caller's real identity;
        # its shell is a different process and derives the tree name, which split the
        # review's attribution from the reviewer (B-ddflow-review-wrong-agent-name).
        # Recorded for the harness, exactly as a legacy `ddflow_identify` is (Bfad021e8d9),
        # so the same agent's shell commands — a shelled-out `ddflow review` above all —
        # take the same name instead of a derived one.
        if per_call:
            harness_identity.declare(self.repo, per_call, scope=HR.session_fingerprint(os.environ))
        # The typed path, when this tool has one. No argv, no re-parsing, no
        # scraping stdout, and no swapping process-global streams -- which is what
        # made the string path non-reentrant. `api` is where a protocol adapter
        # belongs: above the domain, beside the other surface, not THROUGH it.
        if task_mode == "worker":
            worker = _TASKS.create_worker(self, msg, agent)
            if not worker.get(_TASKS.FALLBACK):
                return worker
            # Capacity is a scheduling limit, not an operation failure. Fall back to the
            # normal typed call instead of dropping or falsely failing the caller's request.
        if spec.get("identify") and modern:
            return _ok(mid, _text(_modern_identify_note(agent)))
        if spec.get("identify"):
            return _ok(mid, self._identify(args))
        if "api" in spec:
            reply = self._call_api(
                mid,
                _Call(
                    name,
                    spec,
                    args,
                    agent,
                    per_call,
                    params,
                    modern,
                    allow_older,
                    retired,
                    used,
                    routed.warning if routed else "",
                ),
            )
            return _TASKS.job_reply(self, reply, agent) if task_mode == "job" else reply
        # No argv fallback. Every tool declares `api`, `ARGV_TOOLS_CEILING` is 0, and
        # `test_every_tool_has_exactly_one_dispatch_mechanism` requires exactly one
        # mechanism per tool — so a tool arriving here has NO dispatch, which is a
        # packaging fault rather than a caller error. Said plainly instead of falling
        # through to a path that no longer exists.
        return _ok(
            mid,
            _text(
                f"{name} declares no dispatch mechanism. This is a ddflow bug, not a "
                f"problem with the call.",
                error=True,
            ),
        )

    @staticmethod
    def _split_allow_older(args: dict[str, Any]) -> tuple[dict[str, Any], Any]:
        """The arguments without `allow_older_version`, and its value (None when not given)."""
        if ALLOW_OLDER not in args:
            return args, None
        rest = dict(args)
        return rest, rest.pop(ALLOW_OLDER)

    @staticmethod
    def _split_retired(spec: dict[str, Any], args: dict[str, Any]) -> tuple[dict[str, Any], Any]:
        """The arguments without those kept only for older callers, and which were given."""
        retired = {n: why for n, why in (spec.get("deprecated") or {}).items() if n in args}
        return {k: v for k, v in args.items() if k not in retired}, retired

    def _first_call_note(self, tool: str, agent: str) -> str:
        """The session start, once, on the first call of this connection (api.firstcall).
        A start that could not be built is tried again on the next call, at most
        `_FIRST_CALL_TRIES` times, so a transient failure does not cost the connection it."""
        if self._first_call_done:
            return ""
        note = _api().first_call_preamble(self.repo, agent, tool, self.client_info)
        self._first_call_tries += 1
        if note is not None or self._first_call_tries >= _FIRST_CALL_TRIES:
            self._first_call_done = True
        return note or ""

    @staticmethod
    def _check_call(name: str, spec: Any, args: dict[str, Any], clash: Any) -> str:
        """Why a `tools/call` cannot be run as asked ("" when it can): an unknown tool, a
        clashing spelling, a missing required argument, or an argument the tool lacks."""
        if spec is None:
            return f"unknown tool {name!r}. Available: {', '.join(sorted(TOOLS))}" + (
                _REGISTRY.unknown_tool_hint(TOOLS, name)
            )
        if clash:
            return f"bad arguments: {clash}"
        missing = [
            n for n, (_t, _d, req) in spec["properties"].items() if req and args.get(n) is None
        ]
        if missing:
            return f"missing required argument(s): {', '.join(missing)}"
        # An argument this tool does not have is an ERROR, not something to drop.
        # Every schema here declares `additionalProperties: false` and nothing
        # enforced it, so a caller passing `id="D1"` to a tool with no `id` got a
        # success and a decision under a generated id — then `supersedes: D1`
        # pointed at nothing. Silence at an API boundary is the silent-knob-drop
        # class, and an agent cannot see it at all: it has only the reply.
        known = _properties(spec)
        unknown = sorted(set(args) - set(known))
        if unknown:
            return (
                f"unknown argument(s) for {name}: {', '.join(unknown)}. "
                f"Known: {', '.join(sorted(set(known) - set(spec.get('deprecated') or {})))}"
                + _REGISTRY.unknown_arg_hint(
                    set(known) - set(spec.get("deprecated") or {}), unknown
                )
            )
        return ""

    def _identify(self, args: dict[str, Any]) -> dict[str, Any]:
        """`ddflow_identify` on a legacy connection: declare who this connection is."""
        want = args.get("agent", "")
        if not isinstance(want, str):
            return _text("agent must be a string", error=True)
        want = want.strip()
        # A name that is not usable as a log shard filename is refused HERE,
        # where the agent can read the reason and retry, rather than at the
        # first write -- by which point the caller believes it is identified.
        if want and not AN.is_valid(want):
            return _text(AN.refusal(want), error=True)
        self.agent = want
        # The same agent's shell commands take it too (Bfad021e8d9).

        shell = harness_identity.declare(self.repo, want, scope=HR.session_fingerprint(os.environ))
        if want:
            detail = "declared on this connection" + (
                f"; {shell}: pass --agent to the CLI" if shell else ", and for its shell"
            )
        else:
            want_who, detail = _default_agent(self.repo)
            who = want_who
            detail = f"not declared; {detail}"
        who = want or who
        note = ""
        if not want and detail.endswith("working tree"):
            note = (
                " Every agent in this tree derives the SAME name, so if you are "
                "one of several here, declare one."
            )
        if not want and shell:
            note += f" Its shell may still use the previous name ({shell})."
        return _text(
            f"identified as {who!r} ({detail}). Claims, gate outcomes and "
            f"reviews on this connection are attributed to it.{note}"
        )

    def _failed(self, mid: Any, call: _Call, exc: Exception) -> dict[str, Any] | None:
        """The answer to a tool whose `api` raised: a refusal, a malformed call, a declared exit;
        None for a bug, which the caller re-raises."""
        name, args = call.name, call.args
        # One table with the CLI (`exit_for`, B5f3a650c40). A refusal -- a
        # class declaring exit 3 -- is a result to act on, not a failed call;
        # an undeclared Key/Type/ValueError is a malformed call; anything else
        # is a bug, answered as an internal error below.
        code = exit_for(exc)
        if code == REFUSED:
            if (stale := _upgrade.refusal(self, exc)) is not None:
                return _member_reply(mid, call, stale)
            return _member_reply(mid, call, _text(str(exc), meta={"exit": REFUSED}))
        if declared_exit(exc) is None and isinstance(exc, (KeyError, TypeError, ValueError)):
            bad = _text(f"bad arguments: {exc}", error=True)
            return _member_reply(mid, call, _codeskew.append_note(bad, name, args))
        if code is None:
            if (stale := _codeskew.refusal(name, args, exc)) is not None:
                # A stale server's mixed modules, not an internal error.
                return _member_reply(mid, call, stale)
            return None
        if getattr(exc, "busy", False):  # nothing was written: say when to repeat the call
            meta = {"exit": code, "busy": True, "retry_in_s": exc.retry_in_s, "holder": exc.holder}
            return _member_reply(mid, call, _text(str(exc), meta=meta))
        failed = code not in (OK, NOTHING)  # 2 is "nothing", not an error
        body = f"{type(exc).__name__}: {exc}"  # as the CLI prints it
        return _member_reply(mid, call, _text(body, error=failed, meta={"exit": code}))

    def _fresh(self, call: _Call, busy_s: float = 0.0) -> dict[str, Any] | None:
        """A write a stale server hands to a fresh process (`mcp_codeskew.fresh_write`), as
        the identity and from the tree this server would have used; None to run it here."""
        where = self.repo
        if call.name == "ddflow_claim" and not self._someone_else(call.per_call):
            where = self.called_from or self.repo
        who = call.agent or _default_agent(self.repo)[0]
        out = _codeskew.fresh_write(
            self,
            call.name,
            call.args,
            who,
            where=where,
            allow_older=call.allow_older,
            busy_after_s=busy_s,
        )
        meta = (out or {}).get("_meta") or {}
        if meta.get("exit") == NOTHING:  # a busy answer of the fresh process: the same reply
            busy = _surf().busy_meta("\n".join(c.get("text", "") for c in out["content"]))
            if busy:  # its lines carry the answer among others: the answer alone leads, once
                rest = [c for c in out["content"] if busy["text"] not in c.get("text", "")]
                out["content"] = [{"type": "text", "text": busy.pop("text")}, *rest]
                meta.update(busy)
        return out

    def _call_api(self, mid: Any, call: _Call) -> dict[str, Any]:
        """Run the call, its footers included, inside its bound on the events lock
        (`_core.busy_after_s`; none for a tool that is not `BUSY_BOUND`)."""
        surf = _surf()  # the events lock's bound, through the api layer
        with surf.bounded_wait(busy_after_s(self.repo, call.name)) as bound:
            try:
                surf.busy_if_stuck(surf.events_lock(self.repo))
            except surf.AppendLockTimeout as exc:
                return self._failed(mid, call, exc) or {}
            # a fresh process gets what is left, not a bound of its own (0 would mean "none")
            with noting_private() as left_out:
                reply = self._run_api(mid, call, max(bound.left, 0.1) if bound else 0.0)
            return _say_left_out(reply) if left_out else reply

    def _run_api(self, mid: Any, call: _Call, wait_s: float) -> dict[str, Any]:
        """Run a tool's typed `api` and shape its reply, footers last."""
        name, spec, args, agent = call.name, call.spec, call.args, call.agent
        if name in _codeskew.FRESH_WRITES and (fresh := self._fresh(call, wait_s)):
            return _member_reply(mid, call, fresh)
        try:
            if call.allow_older is not None:
                self._override_skew(call.allow_older, agent)
            result = self._invoke(spec, args, agent, call.per_call, call.params)
            if name == "ddflow_list":
                result = _finish_list_read(self.repo, result, args)
        except Exception as exc:
            if (answer := self._failed(mid, call, exc)) is None:
                raise  # a bug: the transport answers it as an internal error
            return answer
        # `text` may be a bool or a predicate on the arguments: `render`
        # returns a document with `--show` and a file list without it, and which
        # it is cannot be known until the call.
        # Both may be a value or a predicate on the arguments: `render` returns
        # a document with `--show` and a file list without it, and which it is
        # cannot be known until the call. Resolved together so the two can never
        # disagree -- a text encoding over a tuple payload is a TypeError.
        wants_text = spec.get("text", False)
        payload = spec.get("payload", "")
        if callable(wants_text):
            wants_text = wants_text(args)
        if callable(payload):
            # A declared selector chooses the response form from the call AND may retain
            # result-only optional fields. MCP has the bound named arguments here, before
            # Outcome.body's result-side projection; the parsed CLI handlers likewise choose
            # from their parse/full Outcome before asking body for the selected content.
            # One fresh dict gives both views to ONE invocation: validated args win aliases,
            # result.data stays untouched, and _invoke has already received the original args.
            payload = payload({**result.data, **args})
        out = _outcome_result(
            result,
            payload,
            as_text=bool(wants_text),
            bound=_bounds().get(name),
            args=args,
            command=_REGISTRY.command_for_call(name, args),
            structured=self._structured(call.modern)
            and "outputSchema" in _result_declaration(name, spec),
            hint=(
                (
                    lambda body: _NEXT.hints(
                        name, args, body, self.tier, limit=self._next_limit, rare=self.rare
                    )
                )
                if self._next_limit
                else None
            ),
        )
        # The footer goes on LAST, after the reason block, so it never comes between
        # a caller and the answer it asked for — `content[0]` is still the body and
        # `jtool`-style consumers are untouched.
        if name == "ddflow_help" and (tiered := tier_note(self.tier, rare=self.rare)):
            out["content"].append({"type": "text", "text": tiered})
        if call.retired:
            out["content"].append({"type": "text", "text": deprecation_note(name, call.retired)})
        for alias in self._notices.fresh(call.used):
            out["content"].append({"type": "text", "text": f"note: {alias.notice()}"})
        for note in (
            self._first_call_note(name, agent),
            self._deferred_notice(),
            _obligation_footer(self),
            _upgrade.footer(self, _STALE_CHECK_EVERY_S),
            _codeskew.footer(self, _STALE_CHECK_EVERY_S),
        ):
            if note:
                out["content"].append({"type": "text", "text": note})
        return _member_reply(mid, call, out)

    def _m_resources_list(self, msg: dict[str, Any], modern: bool) -> dict[str, Any] | None:
        declared = _api().record_resource_listing()  # the kinds that declare a resource
        return _ok(msg.get("id"), {"resources": [r.listing() for r in RESOURCES] + declared})

    def _m_resources_read(self, msg: dict[str, Any], modern: bool) -> dict[str, Any] | None:
        mid = msg.get("id")
        uri = (msg.get("params") or {}).get("uri", "")
        resource = RESOURCE_BY_URI.get(uri)
        if resource is None:
            text = _api().record_resource_read(self.repo, uri)
            if text is None:
                return _err(mid, -32602, f"unknown resource {uri!r}")
            return _ok(mid, {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": text}]})
        return _ok(
            mid,
            {
                "contents": [
                    {"uri": uri, "mimeType": resource.mime, "text": resource.read(self.repo)}
                ]
            },
        )

    def _m_prompts_list(self, msg: dict[str, Any], modern: bool) -> dict[str, Any] | None:
        return _ok(
            msg.get("id"),
            {
                "prompts": [
                    {
                        "name": name,
                        "title": title,
                        "description": desc,
                        "arguments": [
                            {
                                "name": arg,
                                "description": f"Optional: narrow the workflow to {arg}.",
                                "required": False,
                            }
                            for arg in args
                        ],
                    }
                    # `all_commands`, not `COMMANDS`: operator-defined `[[macro]]`
                    # blocks are listed beside the shipped workflows, because a mode
                    # that has to be asked for by name is a mode nobody finds.
                    for name, (title, desc, args) in sorted(
                        _surf().prompt_commands(self.repo).items()
                    )
                ]
            },
        )

    def _m_prompts_get(self, msg: dict[str, Any], modern: bool) -> dict[str, Any] | None:
        mid = msg.get("id")
        params = msg.get("params") or {}
        name = params.get("name", "")
        args = params.get("arguments") or {}
        surf = _surf()
        known = surf.prompt_commands(self.repo)
        if name not in known:
            return _err(
                mid,
                -32602,
                f"unknown prompt {name!r}. Known: {', '.join(sorted(known))}"
                + surf.prompt_not_loaded_note(self.repo),
            )
        try:
            # The one rendering `ddflow prompts get` and the `ddflow_prompts` tool share.
            text = surf.render_prompt(name, self.repo, args)
        except (surf.TemplateError, surf.MacroError) as exc:
            return _err(mid, -32602, str(exc))
        return _ok(
            mid,
            {
                "description": known[name][1],
                "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
            },
        )

    def _task_method(self, msg: dict[str, Any], modern: bool, fn: Any) -> dict[str, Any]:
        """`tasks/get|update|cancel`: only for a client that declared the extension on this
        request, with `[mcp].tasks = auto`; for any other it is a method that does not exist."""
        mid = msg.get("id")
        if not (modern and _TASKS.declared(msg) and _TASKS.enabled(self.repo)):
            return _err(mid, -32601, f"method not found: {msg.get('method')}")
        params = msg.get("params")
        task_id = params.get("taskId") if isinstance(params, dict) else None
        agent = self._caller(params if isinstance(params, dict) else {}, {}, modern)[0]
        try:
            return _ok(mid, fn(self.repo, task_id, agent))
        except ValueError as exc:
            return _err(mid, protocol.INVALID_PARAMS, str(exc))

    def _m_tasks_get(self, msg: dict[str, Any], modern: bool) -> dict[str, Any] | None:
        return self._task_method(msg, modern, _TASKS.get)

    def _m_tasks_update(self, msg: dict[str, Any], modern: bool) -> dict[str, Any] | None:
        return self._task_method(msg, modern, _TASKS.update)

    def _m_tasks_cancel(self, msg: dict[str, Any], modern: bool) -> dict[str, Any] | None:
        return self._task_method(msg, modern, _TASKS.cancel)

    #: Method name -> handler: what `_dispatch` looks a message up in.
    _METHODS: ClassVar[dict[str, Callable[..., dict[str, Any] | None]]] = {
        "initialize": _m_initialize,
        "notifications/initialized": _m_silent,
        "notifications/cancelled": _m_silent,
        "ping": _m_ping,
        "tools/list": _m_tools_list,
        "tools/call": _m_tools_call,
        "resources/list": _m_resources_list,
        "resources/read": _m_resources_read,
        "prompts/list": _m_prompts_list,
        "prompts/get": _m_prompts_get,
        MCP.TASKS_GET: _m_tasks_get,
        MCP.TASKS_UPDATE: _m_tasks_update,
        MCP.TASKS_CANCEL: _m_tasks_cancel,
    }
