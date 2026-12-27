"""The commit hook: install, uninstall, status, or run the check itself.

Also the canonical-event handlers (`_HOOK_HANDLERS`) the ``ddflow hooks run`` path
dispatches to, one per harness-registered event.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from ...config import Config
from ...core import outcome as O
from ...core.model import fold
from ...infra import worktree as W
from ...services import claudehooks as CH
from ...services import continuation as CS
from ...services import drift_notice as DN
from ...services import enforce as E
from ...services import file_consent as FCO
from ...services import forbidden as FB
from ...services import forbidden_config as FC
from ...services import guard_runs as GR
from ...services import harnessreg as HR
from ...services import hook_callers as HC
from ...services import hookdoors as HD
from ...services import hookio as HI
from ...services import hookwriters as HW
from ...services import identity as ID
from ...services import sessions as S
from ...services.dispatch import nudge as N
from ...services.harnessreg_schema import RETIRED_HARNESSES
from ...services.swarm import lanehooks_check as CK
from .._base import _load
from ..dispatch import dispatch as _dispatch
from .hooks_agents import (  # noqa: F401 -- names re-exported by api.setup
    _harness_hooks,
    _hook_line,
    _hook_remedy,
    _hook_spec,
    _hooks_status,
    _matcher_lines,
    _precompact_line,
    _pretool_line,
    _prompt_hook_line,
    _state_line,
)
from .hooks_continuation import _asked_unfinished
from .hooks_continuation import _continuation as _decide_continuation
from .hooks_continuation import _other_open_session as _sib
from .hooks_continuation import _stop_at_end as _decide_stop_at_end
from .session import _check_msg, _record_compaction, _session_start

#: The session-end sibling check, a name tests patch (Be404de308f).
_other_open_session = _sib


def _agent_hooks(repo: Path, action: str, *, claude: bool) -> list[str]:
    """Install or remove every table hook of the named harnesses (`claudehooks.HOOKS`)."""

    want = {"claude": claude}
    msgs: list[str] = []
    # The descriptor decides which rows are this agent's and where they live, as for --harness.
    for h in (s for agent, on in want.items() if on for s in HW.specs(HR.get(agent))):
        if action != "install":
            msgs.append(CH.uninstall_spec(repo, h))
            continue
        if msg := CH.install_spec(repo, h):
            msgs.append(msg)
        # Said once, after the first hook: every line points where this one does.
        if h.name == "session-start" and (note := E.redirect_note(CH.command(h))):
            msgs.append(note)
    return msgs


def _agent_hooks_outcome(
    repo: Path,
    action: str,
    claude: bool,
    harness: str,
    *,
    tree: Path | None = None,
    agent: str = "",
) -> O.Outcome:
    """`hooks install|uninstall` for the agents' own hooks: the Claude flag and any
    harness the descriptors name, all of them when given together (the first problem
    stops the rest and is the answer).

    An agent's settings file is COMMITTED, so it is written in ``tree``, the caller's own
    checkout (`infra.worktree.files_tree`): from a linked worktree the primary's copy was
    written and the worktree's never (B556283b2cc). The git hooks reported beside it
    (``installed``) are the repository's, shared by every worktree."""
    tree = tree or repo
    msgs: list[str] = []
    if harness in RETIRED_HARNESSES:  # a clear refusal, nothing written or read
        why = RETIRED_HARNESSES[harness]
        return O.refused("hooks", why, message=why, installed=E.installed(repo))
    ids = [i for i, on in ((HR.default_id(), claude), (harness, bool(harness))) if on]
    consent = FCO.begin(repo, tree, FCO.hook_files(ids) if action == "install" else [], agent)
    if consent.why:
        return O.refused("hooks", consent.why, message=consent.why, installed=E.installed(repo))
    if claude:
        try:
            msgs += _agent_hooks(tree, action, claude=claude)
        except CH.NewerSettings as exc:  # a newer ddflow's entry: upgrade, not a failure
            return O.refused("hooks", str(exc), message=str(exc), installed=E.installed(repo))
        except CH.SettingsError as exc:
            return O.failed("hooks", str(exc), message=str(exc), installed=E.installed(repo))
    if harness:
        got = _harness_hooks(tree, action, harness)
        if got.exit != O.OK:
            return got
        msgs.append(got.data["message"])
    if action == "install":
        msgs += _matcher_lines(tree, agent, claude, harness) + consent.record()
    return O.ok(
        "hooks",
        message="\n".join(msgs),
        installed=E.installed(repo),
        **({"session_hook": CH.installed(tree)} if claude else {}),
    )


def _prompt_core(repo: Path, agent: str, session_id: str, text: str, model: str) -> O.Outcome:
    """Record one operator prompt (redacted inside `sessions.capture_prompt`). Raises on a
    problem; both callers turn that into a quiet `skipped`."""

    cfg = Config.load(repo)
    # A short lock wait: the hook must not make the operator's turn wait on a busy log.
    log, _who = ID.open_log(repo, cfg, agent, lock_timeout_s=min(cfg.lease.acquire_timeout_s, 3.0))
    result = S.capture_prompt(
        log,
        cfg,
        session_id,
        text,
        model=model,
        tool="hook",
        # This runs in the process the harness started for the hook: its start is
        # the firing, and the imports and log read since are its own delay.
        fired_at=S.process_started_at(),
    )
    return O.ok("hooks", message="", result=result)


def _capture_prompt(repo: Path, stdin: str, agent: str) -> O.Outcome:
    """What the prompt hook does with the harness's JSON. NEVER fails the user's turn:
    every problem becomes a quiet `skipped` with the reason, and the exit is always 0.

    Redaction happens inside `sessions.capture_prompt`, before the event is built.
    """

    try:
        payload = json.loads(stdin) if stdin.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("the hook's stdin is not a JSON object")
        text = payload.get("prompt")
        if not isinstance(text, str):
            return O.ok("hooks", message="", result="skipped", why="no prompt in the hook JSON")
        sid = str(payload.get("session_id") or payload.get("conversation_id") or "")
        problem = ""
        try:  # the legacy alias resets the continuation count and reads the session phrase too
            CS.on_prompt(repo, Config.load(repo), S.harness_sid(sid), text)
        except (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError) as exc:
            # capture still runs (a hook must not break the prompt it observes), but say it
            problem = f"the continuation switch could not be written ({type(exc).__name__}: {exc})"
        out = _prompt_core(repo, agent, sid, text, str(payload.get("model") or ""))
        if problem:
            out.data["why"] = "; ".join(x for x in (out.data.get("why"), problem) if x)
        return out
    except Exception as exc:  # a hook must not break the prompt it observes
        return O.ok("hooks", message="", result="skipped", why=f"{type(exc).__name__}: {exc}")


@dataclass(frozen=True)
class _HookResult:
    """What one canonical event's handler produced."""

    context: str = ""  #: text the agent should see, shaped by its emitter ("" for none)
    note: str = ""  #: a diagnostic for stderr; never a decision
    result: str = ""  #: what the handler did, for tests and `--json`
    deny: str = ""  #: pre_tool only: refuse the tool call, showing the agent this reason
    #: stop only: keep the agent going with this prompt (the continuation decision, its
    #: harness's `[continuation].mechanism` shapes the reply)
    proceed: str = ""


def _synth_stdin(p) -> str:
    """The payload as the existing handlers read it: the dialect-independent facts
    (`session_id`, `source`) laid over the agent's own JSON."""
    raw = dict(p.raw)
    if p.session_id:
        raw["session_id"] = p.session_id
    if p.source:
        raw["source"] = p.source
    return json.dumps(raw)


def _on_session_start(repo: Path, agent: str, p, plan, *, dry_run: bool = False) -> _HookResult:
    if "session_start" not in plan.inject:
        # This agent's SessionStart hook cannot show the model anything, so building the
        # brief (an external sync, a cadence check, the log fold) would be wasted work.
        return _HookResult(result="not injectable")
    out = _session_start(repo, agent, _synth_stdin(p), dry_run=dry_run)
    hint = "" if dry_run else N.for_hook(repo, "session_start", agent, plan=_dispatch)
    return _HookResult(
        context="\n".join(filter(None, (out.data["message"], hint))), result="injected"
    )


def _on_prompt(repo: Path, agent: str, p, plan, *, dry_run: bool = False) -> _HookResult:
    if p.prompt is None:
        return _HookResult(result="skipped")  # silent, as the prompt hook always was
    if dry_run:  # the probe records nothing: the reply is shaped, the log stays untouched
        return _HookResult(result="not recorded (dry-run)")
    # first, whatever capture does: the operator spoke, so the continuation count restarts and
    # a session phrase sets its mode (B: an off phrase must hold even when capture fails)
    try:
        switched = CS.on_prompt(
            repo,
            Config.load(repo),
            S.harness_sid(p.session_id),
            p.prompt,
            getattr(plan, "harness", ""),
        )
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError) as exc:
        switched = f"the continuation switch could not be read ({type(exc).__name__}: {exc})"
    try:
        out = _prompt_core(repo, agent, p.session_id, p.prompt, p.model)
    except Exception:  # a hook must not break the prompt it observes
        return _HookResult(result="skipped", context=switched and f"ddflow: {switched}.")
    hint = N.for_hook(
        repo, "prompt", agent, plan=_dispatch
    )  # "" unless [dispatch].nudge is on; never raises
    here = getattr(p, "cwd", "")  # the tree the agent works in; "" when the harness names none
    moved = DN.for_tree(repo, Path(here), "hook") if here else ""  # once per change of the base
    return _HookResult(
        context="\n".join(filter(None, (moved, hint, switched and f"ddflow: {switched}."))),
        result=str(out.data.get("result", "")),
    )


def _on_pre_compact(repo: Path, agent: str, p, plan, *, dry_run: bool = False) -> _HookResult:
    if p.malformed:
        return _HookResult(
            result="skipped",
            note="ddflow pre-compact: ValueError: the hook's stdin is not a JSON object",
        )
    if dry_run:
        # Nothing is recorded, so nothing can block: the note says a probe was computed.
        return _HookResult(result="dry-run", note="ddflow pre-compact: dry-run")
    out = _record_compaction(repo, _synth_stdin(p), agent)
    result = str(out.data.get("result", ""))
    # stdout stays empty: PreCompact output can only block, never inform (B195). Why a run
    # recorded nothing goes to stderr, which no agent treats as a decision.
    note = "" if result in ("recorded", "off") else str(out.data.get("why") or result)
    return _HookResult(result=result, note=note and f"ddflow pre-compact: {note}")


def _config_guard(repo: Path, p, plan, cfg: Config) -> _HookResult | None:
    """The refusal of an edit tool's call that would loosen a person-only setting in a config file
    in force, whatever the lease covers."""
    why = FC.tool_problem(
        repo,
        p.args or CK.tool_args(p.raw),
        _written(p, plan, cfg),
        Path(p.cwd or Path.cwd()),
    )
    return _HookResult(result="denied", deny=why, note=why) if why else None


def _written(p, plan, cfg: Config) -> list[str]:
    """The file paths the tool call may write."""
    return CK.paths_of(
        p.raw,
        cfg.locks.write_tools,
        args=p.args,
        tool=p.tool,
        write_paths=plan.write_paths,
        read_tools=plan.read_tools,
    )


def _lease_guard(
    repo: Path, who: Callable[[], ID.AgentId], p, plan, cfg: Config, said: list[_HookResult]
) -> _HookResult | None:
    """The lease-glob check for a tool call that names a file path (reuses the lane check,
    SW-lane-hooks): a write outside the globs is refused before it happens, and an agent
    holding no live lease is stopped. A matched worktree-bound lease roots paths at its tree;
    the repo root remains the fallback for no-tree leases and legacy hook callers. What it has to
    say of a call it allows goes to ``said``."""
    paths = _written(p, plan, cfg)
    if not paths or cfg.locks.mode == "off":
        return None
    me = who()
    launched = me.source in ("env", "explicit")  # named from outside, as a launcher does
    if me.source == "derived" and (known := HC.name_of(repo, HC.sub_id(p.raw))):
        me = ID.AgentId(known, "explicit")  # the name this subagent holds its lease under
    code, text = CK.verdict(
        repo,
        me.id,
        paths,
        Path(p.cwd or Path.cwd()),
        root=repo,
        # Provenance, not comparison with a name, distinguishes an actually derived
        # identity from an explicit/ambient name that merely has the same string.
        derived_identity=me.source == "derived",
        project_only=not launched,
    )
    if code != CK.REFUSE:
        if text:  # allowed without having been checked (B-pretool-drops-not-checked-note)
            said.append(_HookResult(result="allowed", note=text))
        return None
    if cfg.locks.mode == "log":  # noted and allowed, never a blocker
        said.append(_HookResult(result="logged", note=text))
        return None
    return _HookResult(result="denied", deny=text, note=text)


def _command_guard(
    repo: Path,
    who: Callable[[], ID.AgentId],
    p,
    plan,
    cfg: Config,
    unread: Exception | None,
    *,
    dry_run: bool,
) -> _HookResult | None:
    """The refusal of a Bash command that breaks `[hooks].forbidden_commands`, recorded.
    ``unread`` is why ``cfg`` is the built-in config, not the project's."""
    command = p.command or CK.tool_args(p.raw).get("command")
    shells = CK.shell_tools((*cfg.hooks.shell_tools, *plan.shell_tools))
    if p.tool.lower() not in shells or not isinstance(command, str):
        return None
    refusal = FB.check(command, cfg, cwd=p.cwd or Path.cwd())
    if refusal is None:
        if not dry_run:
            HC.learn(repo, HC.sub_id(p.raw), command)
        return None
    msg = refusal.message() + (FB.built_in_note(unread) if unread else "")
    with GR.Attempt() as noted:  # an unrecorded refusal is still a refusal
        # Only a refusal that holds is recorded: a reply merely documented, or marked
        # unverified by its descriptor, was never shown to block.
        h = HR.get(p.harness)
        if not dry_run and h is not None and HI.native_door(plan.deny_dialect, h.facts):
            log, _who = ID.open_log(
                repo, cfg, who().id, lock_timeout_s=min(cfg.lease.acquire_timeout_s, 3.0)
            )
            FB.record(log, cfg, refusal, p.session_id, p.harness)
    lost = f" (not recorded: {type(noted.error).__name__}: {noted.error})" if noted.error else ""
    return _HookResult(result="denied", deny=msg, note=f"{msg}{lost}")


def _on_pre_tool(
    repo: Path,
    who: Callable[[], ID.AgentId],
    p,
    plan,
    *,
    dry_run: bool = False,
    no_input: bool = False,
) -> _HookResult:
    """Refuse a file write outside the agent's lease globs, or a Bash command that breaks
    `[hooks].forbidden_commands`, before it runs. Anything else (another tool, no path, no
    command) is allowed, and so is a call no guard refused while one could not run: a guard that
    fails closed on its own bug would stop every command the agent runs. A refusal one of them
    did reach stands, whatever fails beside it.

    ``who`` names the caller. It is asked only for a lease check and to record a refusal:
    a tree-derived name folds the whole log, and an allowed command needs none. ``no_input``: the
    harness's JSON never arrived or could not be read, so there is nothing to judge."""
    cfg, unread = FB.load_config(repo)
    said: list[_HookResult] = []

    def lease() -> _HookResult | None:
        if unread is not None:  # only the command check has built-in settings to fall back on
            raise unread
        return _lease_guard(repo, who, p, plan, cfg, said)

    with GR.noting() as missed:
        if no_input:
            GR.unchecked("the tool call, because its hook input is missing or not a JSON object")
        refused = GR.first_refusal(
            (
                lambda: _config_guard(repo, p, plan, cfg),
                lease,
                lambda: _command_guard(repo, who, p, plan, cfg, unread, dry_run=dry_run),
            )
        )
    if refused is not None:
        return refused
    note = "\n".join((*(r.note for r in said), *missed))
    return _HookResult(result=said[0].result if said else "allowed", note=note)


def _on_lifecycle(
    repo: Path, agent: str, p, plan, *, dry_run: bool = False, ending: bool
) -> _HookResult:
    """Stop (after a turn) and SessionEnd: the in-flight note, and for SessionEnd the end.
    A hook problem is a stderr note, never a failure of the turn."""
    if p.malformed:
        return _HookResult(result="skipped", note="ddflow hooks: the hook's stdin is not JSON")
    sid = S.harness_sid(p.session_id)
    if not sid:
        return _HookResult(result="skipped")  # nothing to attribute it to; quiet, as ever
    if dry_run:
        return _HookResult(result="dry-run", note="ddflow hooks: dry-run")
    cfg = Config.load(repo)
    if not ending and not cfg.session.inflight_note:
        return _HookResult(result="off")  # before anything is written, a phantom session included
    log, who = ID.open_log(repo, cfg, agent, lock_timeout_s=min(cfg.lease.acquire_timeout_s, 3.0))
    events = log.read_all()
    st = fold(events, strict=False)
    if sid not in st.sessions:
        log.append("session.started", sid, {"tool": "hook", "cwd": str(Path.cwd())})
        events = log.read_all()
        st = fold(events, strict=False)
    if ending:
        closed = S.close_ended(log, cfg, sid, events, st, str(p.raw.get("reason") or ""))
        # The sibling check reads the log AFTER this session's end is appended: of two sessions
        # of one agent ending at once, the later reader sees the other ended and pauses, so the
        # work is never left to a lapsing lease by both skipping (roborev 5202).
        fresh = fold(log.read_all(), strict=False)
        note = _decide_stop_at_end(
            repo, cfg, fresh, sid, who.id, str(p.raw.get("reason") or ""),
            check=lambda st, a, s: _other_open_session(st, a, s),  # noqa: PLW0108 -- read at call time
        )  # fmt: skip
        return _HookResult(result=closed, note=note)
    return _HookResult(result=S.record_inflight(log, cfg, sid, events, st, who.id))


def _on_stop(repo: Path, agent: str, p, plan, *, dry_run: bool = False) -> _HookResult:
    """After a turn: the in-flight note, then the continuation decision (P-agent-parity.continuation):
    ddflow, not the agent, says whether it goes on. Never raises: a problem is the hook's note."""
    res = _on_lifecycle(repo, agent, p, plan, dry_run=dry_run, ending=False)
    if dry_run or p.malformed:
        return res
    try:
        text, why = _decide_continuation(repo, agent, p, plan)
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError) as exc:
        text, why = "", f"ddflow hooks: continuation not decided: {type(exc).__name__}: {exc}"
    note = "\n".join(x for x in (res.note, why) if x)
    return _HookResult(context=res.context, note=note, result=res.result, proceed=text)


def _on_subagent_stop(repo: Path, agent: str, p, plan, *, dry_run: bool = False) -> _HookResult:
    return _HookResult(**_asked_unfinished(repo, p, plan, dry_run=dry_run))


def _on_session_end(repo: Path, agent: str, p, plan, *, dry_run: bool = False) -> _HookResult:
    return _on_lifecycle(repo, agent, p, plan, dry_run=dry_run, ending=True)


def _on_nothing(repo: Path, agent: str, p, plan, *, dry_run: bool = False) -> _HookResult:
    """post_tool: the entry point accepts it so an agent's hook can be wired to every event
    today; the handler (heartbeat) arrives with the task that needs it."""
    return _HookResult(result="no handler")


#: The events whose hook may carry the change feed (B-rc-changes): a push, not a start.
_PUSH_EVENTS = ("prompt", "pre_tool", "post_tool")


def _with_changes(
    repo: Path, agent: str, event: str, p, plan, res: _HookResult, *, dry_run: bool
) -> _HookResult:
    """``res`` with the change feed's push added as context: only for a harness whose
    descriptor lists ``event`` in ``inject``, never for a refusal or a probe, and never able
    to fail the hook (a feed problem is no reason to stop the turn)."""
    if dry_run or res.deny or res.context or event not in plan.inject:
        return res
    try:
        cfg = Config.load(repo)
        if not cfg.changes.enabled:
            return res
        log, who = ID.open_log(
            repo, cfg, agent, lock_timeout_s=min(cfg.lease.acquire_timeout_s, 3.0)
        )
        paths = CK.paths_of(p.raw, cfg.locks.write_tools)
        text = HD.push(repo, log, cfg, who.id, path=str(paths[0]) if paths else "")
    except (OSError, ValueError, LookupError, TypeError, AttributeError):
        return res  # the dispatcher still answers any other failure with a skipped hook
    return (
        _HookResult(context=text, note=res.note, result=res.result, deny=res.deny) if text else res
    )


#: One handler per canonical event (`harnessreg.CANONICAL_EVENTS`).
_HOOK_HANDLERS = {
    "session_start": _on_session_start,
    "prompt": _on_prompt,
    "pre_compact": _on_pre_compact,
    "pre_tool": _on_pre_tool,
    "post_tool": _on_nothing,
    "stop": _on_stop,
    "subagent_stop": _on_subagent_stop,
    "session_end": _on_session_end,
}


def refusal_exit(harness: str, data: dict[str, Any]) -> int:
    """The process exit of one `hooks run` reply: 2 for a refusal under a dialect that refuses by
    exit code (`[hooks] deny = "exit2"`); 0 for every other run, and for a dry run."""
    if data.get("dry_run") or data.get("result") != "denied":
        return 0
    plan = HI.plan_for(harness)
    return HI.deny_exit_code(plan) if plan is not None else 0


def _run_hook(
    repo: Path,
    event: str,
    harness: str,
    agent: str,
    stdin: str,
    *,
    dry_run: bool = False,
    who: Callable[[], ID.AgentId] | None = None,
) -> O.Outcome:
    """`ddflow hooks run <event> --harness <id>`: normalize the agent's JSON, run the event's
    handler, shape the reply. ALWAYS exit 0 and never raise: a failing hook blocks, in some
    agents, the very turn it observes. Every problem becomes a `note` for stderr.

    `dry_run` computes and shapes the reply the real run would, omitting its
    write-producing sections, and writes no event: probing the hook must not append to
    the committed event log.
    """
    handler = _HOOK_HANDLERS.get(event)
    if handler is None:
        return O.ok(
            "hooks",
            message="",
            stdout="",
            result="skipped",
            note=f"unknown event {event!r}",
            dry_run=dry_run,
        )
    try:
        plan = HI.plan_for(harness)
        if plan is None:
            return O.ok(
                "hooks",
                message="",
                stdout="",
                result="skipped",
                note=RETIRED_HARNESSES.get(harness)
                or f"no command-hook descriptor for harness {harness!r}",
                dry_run=dry_run,
            )
        payload = HI.normalize(plan.normalizer, event, harness, stdin)
        # A plugin harness (kilo, opencode) launches this with no `--agent`: the lane's identity
        # is `DDFLOW_AGENT`. Resolve it once here, as every other surface does, so a handler never
        # judges a live lease for an anonymous "" (B2c2d789546: "lane  holds no live lease").
        # ``who`` is the CLI context's own resolver, so the two agree and one load names both.
        who = who or lru_cache(maxsize=1)(lambda: ID.resolve(repo, Config.load(repo), agent))
        if event == "pre_tool":
            missing = payload.malformed or not stdin.strip()
            res = _on_pre_tool(repo, who, payload, plan, dry_run=dry_run, no_input=missing)
        else:
            res = handler(repo, who().id, payload, plan, dry_run=dry_run)
        # asked for a name only when used, and never once the call is refused
        if event in _PUSH_EVENTS and event in plan.inject and not res.deny:
            res = _with_changes(repo, who().id, event, payload, plan, res, dry_run=dry_run)
        out = HI.emit(plan, event, res.context)
        if res.proceed:  # the continuation's reply replaces the (empty) stop reply
            h = HR.get(harness)
            mech = h.continuation.mechanism if h is not None and h.continuation else ""
            out = CS.emit(mech, res.proceed) or out
        if res.deny:
            denied = HI.emit_deny(plan, event, res.deny)
            if denied is None:
                res = _HookResult(
                    result="not enforceable",
                    note=f"{harness} has no deny reply for ddflow to use; not refused: {res.deny}",
                )
            else:
                out = denied
    except Exception as exc:  # a hook must never stand between the operator and their agent
        return O.ok(
            "hooks",
            message="",
            stdout="",
            result="skipped",
            note=f"{type(exc).__name__}: {exc}",
            dry_run=dry_run,
        )
    return O.ok("hooks", message=out, stdout=out, result=res.result, note=res.note, dry_run=dry_run)


def _installed_hooks(E: Any, repo: Path, msg: str) -> O.Outcome:
    """The outcome of `E.install`'s message (``E`` is `services.enforce`): a refusal over
    a hook a NEWER ddflow wrote is exit 3 (upgrade), any other REFUSED is a failure, the
    rest succeeded."""
    installed = E.installed(repo)
    if E.NEWER_HINT in msg:  # the commit-msg hook's too: install() relabels it NOT INSTALLED
        return O.refused("hooks", msg, message=msg, installed=installed)
    if msg.startswith("REFUSED"):
        return O.failed("hooks", msg, message=msg, installed=installed)
    return O.ok("hooks", message=msg, installed=installed)


def hooks(  # noqa: PLR0913 -- one keyword per hooks mode; the CLI and MCP map 1:1
    repo: Path,
    *,
    action: str = "status",
    force: bool = False,
    claude: bool = False,
    msg_file: str = "",
    agent: str = "",
    stdin: str = "",
    event: str = "",
    harness: str = "",
    dry_run: bool = False,
    where: Path | None = None,
    who: Callable[[], ID.AgentId] | None = None,
) -> O.Outcome:
    """The commit hook: install, uninstall, status, or run the check itself.

    ``where`` is the caller's own location (`--repo` / `DDFLOW_REPO` / cwd): an agent's
    committed settings file is installed in that checkout, the primary or a linked worktree.

    `claude=True` installs or removes the Claude Code SessionStart and UserPromptSubmit
    hooks instead (`services.claudehooks`). `session-start` is what the first runs; `prompt` records the operator's prompt
    from the hook's JSON on `stdin`. `run`'s `dry_run` computes and shapes the reply
    and writes no event. ``who`` names the caller of `run` when a handler needs it; without it
    ``agent`` is resolved here.
    """

    if action == "run":
        return _run_hook(repo, event, harness, agent, stdin, dry_run=dry_run, who=who)
    if action == "session-start":
        return _session_start(repo, agent, stdin)
    if action == "pre-compact":
        return _record_compaction(repo, stdin, agent)
    if action == "prompt":
        return _capture_prompt(repo, stdin, agent)
    if action == "check-msg":
        # The config alone, not `_load`: this runs on EVERY commit, and folding the whole
        # log up front cost ~120 ms on a 5k-event log whether or not a trailer needed the
        # queue. `queue_ids` reads it only when a trailer names an item, from the index
        # when that is current. Nothing here needs the resolved identity.

        return _check_msg(repo, Config.load(repo), msg_file)
    _log, cfg, _st = _load(repo, agent)
    if action in ("install", "uninstall") and (claude or harness):
        tree = W.files_tree(repo, where)
        return _agent_hooks_outcome(repo, action, claude, harness, tree=tree, agent=agent)
    if action == "install":
        return _installed_hooks(E, repo, E.install(repo, force=force))
    if action == "uninstall":
        msg = E.uninstall(repo)
        return O.ok("hooks", message=msg, installed=E.installed(repo))
    if action == "check-commit":
        code, msg = E.check_commit(repo, cfg)
        for check in (E.check_views, E.check_docs, E.check_drift):
            if code != 0:
                break
            ccode, cmsg = check(repo, cfg)
            msg = "\n".join(x for x in (msg, cmsg) if x)
            code = ccode
        data = {
            "message": msg,
            "installed": E.installed(repo),
            "policy": cfg.enforce.commit_without_lease,
        }
        if code == 0:
            return O.ok("hooks", **data)
        return O.Outcome(kind="hooks", data=data, exit=code, reason=msg)

    return _hooks_status(repo, cfg)
