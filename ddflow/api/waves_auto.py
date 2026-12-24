"""Stamping `wave:N` by default (`[waves].auto_stamp`): the guard around ONE command.

It wraps EVERY command, reads included, so the work it adds to a read is a stat of the
caller's own appends; the queue is folded only when the command appended an event that can
move a wave (`moves_waves`).
"""

from __future__ import annotations

import contextlib
import contextvars
from pathlib import Path

from ..config import Config
from ..infra import paths as PATHS
from ..infra.log import APPEND_HOOKS
from ..services import identity as ID
from . import waves

#: Re-entrancy guard: the restamp's own tag events must not trigger another restamp. A
#: ContextVar, not a module flag, so two commands in flight in one process (an MCP server)
#: do not see each other's restamp and skip their own (Bf03dc5a256 review finding).
_STAMPING = contextvars.ContextVar("ddflow_waves_auto_stamping", default=False)


#: Which command's scope the current context is in: the append hook counts a write only
#: when it runs in the scope that installed it, so a second command in another thread of
#: one process (an MCP server) under the same agent name is not counted as this one's.
_SCOPE = contextvars.ContextVar("ddflow_waves_auto_scope", default=None)


#: Fields of an item edit that no wave depends on (`services.waves`: a wave comes from the
#: needs, the parent/umbrella links, the kind and whether the item is open; "glob overlap is
#: ignored"). An update that sets only these cannot move a wave.
#: `written_at` is the commit a body or globs edit was written against (INT-written-at).
#: `globs` has one exception, not judged here because the event does not say what they were: an
#: edit that makes a task under a phase documents-only, or stops it being so, changes which phase
#: needs bind it ([schedule].docs_ignore_phase_needs). That is open as B-globs-edit-skips-restamp;
#: counting every globs edit would bring back B-update-add-globs-slow.
WAVE_NEUTRAL_FIELDS = frozenset({"globs", "resources", "priority", "body", "title", "written_at"})


def _kinds(family: str, names: str) -> set[str]:
    return {f"{family}.{name}" for name in names.split()}


#: Kinds that cannot move a wave whatever they carry: folding one changes nothing a wave comes
#: from (above) on any item. Exact names, never a prefix: a kind this list does not know, a new
#: one of a listed family included, counts as a graph change, so a gap here costs a restamp and
#: never leaves a stale stamp. Add one only with its proof (tests/test_waves_auto_neutral.py folds
#: each onto every shape of graph). NOT here although they look harmless: `item.started` (it takes
#: a finished item out of DONE), `record.extended` (it widens globs) and `record.corrected` (it
#: can replace any field). Gate, lease and worktree events are written for an item that exists.
WAVE_NEUTRAL_KINDS = frozenset(
    _kinds("session", "started prompt note ended updated")
    | _kinds("gate", "started passed failed partial unavailable skipped out_of_order")
    | _kinds("review", "triaged")
    | _kinds("reviewer", "configured approved")
    | _kinds("ask", "requested answered advised consumed withdrawn expired")
    | _kinds("approval", "granted used")
    | _kinds("lease", "acquired renewed released expired waiting")
    | _kinds("item", "paused")
    | _kinds("worktree", "created adopted merged removed")
    | _kinds("branch", "synced")
    | _kinds("merge", "forced reconciled")
    | _kinds("pins", "regenerated")
    | _kinds("controller", "started heartbeat ended handed_off")
    | _kinds("lane", "owned assigned ended exit_reported foreign_id released_for_gate")
    | _kinds("lane", "resume parked resumed discarded")
    | _kinds("recovery", "resumed")
    | _kinds("queue", "enqueued started finished parked")
    | _kinds("job", "started ended")
    | _kinds("ci", "result")
    | _kinds("cadence", "ran")
    | _kinds("bug", "found fixed invalid reopened tagged updated")
    | _kinds("research", "recorded updated")
    | _kinds("lesson", "recorded updated")
    | _kinds("decision", "recorded superseded updated")
    | _kinds("memory", "recorded forgotten redacted updated")
    | _kinds("link", "recorded")
    | _kinds("ddflow", "seen capabilities")
    | _kinds("upgrade", "applied")
    | _kinds("repair", "applied")
)

#: The item edits judged by the fields they set (`WAVE_NEUTRAL_FIELDS`).
_ITEM_EDITS = frozenset({"task.updated", "phase.updated"})


def moves_waves(ev) -> bool:
    """Could ``ev`` change a wave? False for a kind of `WAVE_NEUTRAL_KINDS` and for an item
    edit that sets only `WAVE_NEUTRAL_FIELDS` (see its note on `globs`). Everything else counts, so a restamp is never skipped for a kind nobody has judged: each one folds and
    plans the whole queue (B-update-add-globs-slow, B-restamp-non-graph-events)."""
    kind = getattr(ev, "kind", "") or ""
    if kind in WAVE_NEUTRAL_KINDS:
        return False
    if kind in _ITEM_EDITS:
        data = getattr(ev, "data", None)
        if isinstance(data, dict) and data and set(data) <= WAVE_NEUTRAL_FIELDS:
            return False
    return True


def appender(log):
    """Who ``log`` writes as, for `own_appends`: the name, or for a log whose name would cost a
    load of the log (the pre-tool hook's) a callable that asks when something was appended."""
    return (lambda: log.agent_id) if getattr(log, "unnamed", False) else log.agent_id


@contextlib.contextmanager
def own_appends(root, who, counts=moves_waves, scope=_SCOPE):
    """Counts the events THIS process appends for the caller while the block runs.

    Counted by the append hook, not by shard size: a shard is keyed by agent name, so a
    second PROCESS using the same name grows it too, and that is not this command's write
    (Bc5d4aafb98, rule r-read-verbs-read-only). ``who`` may be a callable (`appender`), asked at
    an append (its answer is the context's, resolved once). ``scope`` is the caller's own context
    variable: two counters nest only when each has one."""
    seen = [0]
    token = object()
    name = who if callable(who) else lambda: who

    def hook(wlog, ev, _start, _end):
        if scope.get() is token and wlog.root == root and counts(ev) and ev.agent == name():
            seen[0] += 1

    APPEND_HOOKS.append(hook)
    reset = scope.set(token)
    try:
        yield seen
    finally:
        scope.reset(reset)
        with contextlib.suppress(ValueError):
            APPEND_HOOKS.remove(hook)


@contextlib.contextmanager
def keep_stamped(repo: Path, cfg, log, agent: str = ""):
    """Around a command: when it appended events that count and the knob is on, restamp the items
    whose wave changed (only those: an unchanged graph writes no event). "Appended" means
    appended by this process for the caller (the append hook), so a read verb never
    restamps because someone else wrote. Never raises."""
    try:
        on = (
            not _STAMPING.get()
            and bool(cfg.waves.auto_stamp)
            # Running the worktree's ddflow (code under test) against ITS OWN primary
            # would write the feature's own events into the live shared log (Bf4eaec64a6).
            and not PATHS.running_from_linked_worktree_against(repo)
        )
        # the identity derives lazily and may fail: resolved HERE, inside the guard; a caller not
        # named yet is asked at an append, whose hooks may fail without failing the append
        counter = own_appends(log.root, appender(log)) if on else None
    except Exception:  # stamping must never break the command it follows
        on, counter = False, None
    if not on:
        yield
        return
    with counter as appended:
        yield
    try:
        if appended[0]:
            _token = _STAMPING.set(True)
            try:
                waves.restamp(repo, agent)
            finally:
                _STAMPING.reset(_token)
    except Exception:  # the command's own result stands
        return


def scope_for(repo: Path, agent: str = ""):
    """`keep_stamped` for a caller that holds no config or log yet (the MCP server)."""
    try:
        cfg = Config.load(repo)
        log, _who = ID.open_log(repo, cfg, agent)
    except Exception:  # a project that cannot load runs the call as before
        return contextlib.nullcontext()
    return keep_stamped(repo, cfg, log, agent)


#: Commands whose own contract is "changes nothing but what they report": a rehearsal of an
#: upgrade checks that the apply leaves items alone, so it must not stamp them (the first
#: command after it does).
NEVER = frozenset({"upgrade"})


def scope_of(ctx, command: str = ""):
    """`keep_stamped` for a CLI context (its repo, config and log), or nothing without one."""
    if command in NEVER:
        return contextlib.nullcontext()
    try:
        return keep_stamped(ctx.repo, ctx.cfg, ctx.log, ctx.requested_agent)
    except AttributeError:
        return contextlib.nullcontext()
