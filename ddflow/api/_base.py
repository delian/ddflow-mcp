"""What every operation in this layer needs before it can answer anything.

Separate from `__init__` so a family module can import it without importing the
package that imports the family module. One file, one import edge, no cycle.
"""

from __future__ import annotations

import time
import weakref
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path

from ..config import Config, LogConfig
from ..core.model import State, extend, fold
from ..infra.log import APPEND_HOOKS, EventLog, read_memo  # noqa: F401  (read_memo: the CLI executor's scope)
from ..infra.log._memo import seed_read
from ..infra.store import seed_fold
from ..services import identity as ID
from ..services import shardmarks as SM
from ..services.choices import overlay
from ..services.leaseclock import localize
from ..services.logview import HeldLoad, follow, in_log_view, view_events, view_state

#: The loads made inside one `load_scope`, by (project, agent); None outside any scope.
#: The fourth tuple element is the shard signature that State was folded from.
_SCOPE: ContextVar[dict[tuple[str, str], tuple[EventLog, Config, State, tuple | None]] | None] = (
    ContextVar("ddflow_load_scope", default=None)
)


#: Whether the current `load_scope` follows appends; its held loads are then checked for freshness.
_FOLLOW: ContextVar[bool] = ContextVar("ddflow_load_scope_follow", default=False)


@contextmanager
def load_scope(*, follow: bool = False) -> Iterator[None]:
    """Within it, `_load` of one project and agent folds the log ONCE and hands every later
    caller the same (log, config, state). For a READ-ONLY burst such as the MCP handshake,
    which asks several readers about the same moment (B-mcp-initialize-folds-log): each
    loading on its own folded the whole log again, ~0.5 s apiece on a real corpus.

    ``follow=True`` is for a WRITER that appends many events in one scope (`review triage --batch`,
    bug B2cd3eb0396): the scope's State is then brought forward by every event appended to its
    project while the scope lasts (`core.model.extend`), so the load after an append is the held
    State plus that event, not another fold of the whole log (seconds each at 300k events). The
    State stays a derived value: the log is still the only record, and a new scope or process
    folds it afresh. It follows this process's appends only: an event another writer lands after
    the last one is caught by the freshness check of the next `_load` (a log whose highest lamport
    is not the State's drops the held load and folds afresh).

    Ports and adapters: no port, no adapter. The api layer (this module) holds the scope; it
    reads the event-log store port (`EventLog`) through the existing `APPEND_HOOKS` observer and
    applies events with the pure `core.model.extend`; there is no I/O of its own."""
    token = _SCOPE.set({})
    follow_token = _FOLLOW.set(follow)
    scope = _SCOPE.get()
    hook = _following(scope) if follow else None
    if hook is not None:
        APPEND_HOOKS.append(hook)
    try:
        yield
    finally:
        if hook is not None and hook in APPEND_HOOKS:
            APPEND_HOOKS.remove(hook)
        _SCOPE.reset(token)
        _FOLLOW.reset(follow_token)


def _following(scope: dict):
    """An append hook that applies each event to the States ``scope`` holds for its project.

    Only when the event is the very next one the held State could see: a fresh append takes the
    lamport after the highest in the whole log, so ``ev.lamport == st.last_lamport + 1`` means no
    other writer's event landed between the fold and this append. Anything else (another agent
    wrote in between, an event `extend` refuses, an error) DROPS the held load, and the next
    `_load` folds the log afresh: the State is never one that the log did not have."""

    def hook(log, ev, _start, _end) -> None:
        root = str(Path(log.root).resolve())
        for key, (_log, _cfg, st, _sig) in list(scope.items()):
            if key[0] != root:
                continue
            _FOLDED_FROM.pop(id(st), None)  # the events it was folded from are now stale
            applied = False
            with suppress(Exception):  # as the append's own guard: an error drops the load
                if _SCOPE.get() is not scope:
                    # appended from another thread or context: that is a foreign writer, and a
                    # State must not be mutated from a context that does not own it
                    raise ValueError("an append from outside the scope")
                if ev.lamport != st.last_lamport + 1:
                    raise ValueError("an event this State did not see came first")
                extend(st, [ev])
                applied = True
            if not applied:
                scope.pop(key, None)

    return hook


#: id(State) -> (weak reference to it, the events it was folded from). A command that needs the
#: events beside the state (`status`, `brief`) asks for the SAME ones instead of reading the log
#: again: an append by another agent in between made a second read newer than the fold, which
#: the command then folded AGAIN (the whole log, ~1 s of a 216k-event brief). The reference is
#: weak and the entry drops with its State, so nothing here outlives the command.
_FOLDED_FROM: dict[int, tuple[weakref.ref, list, tuple | None]] = {}


def remember_events(st: State, events: list, signature: tuple | None = None) -> None:
    key = id(st)
    _FOLDED_FROM[key] = (
        weakref.ref(st, lambda _r, k=key: _FOLDED_FROM.pop(k, None)),
        events,
        signature,
    )
    seed_fold(st, events)  # the index asks for it before folding the same events again


def events_of(st: State) -> list | None:
    """The events ``st`` was folded from by `_load`, or None for a State made elsewhere."""
    held = _FOLDED_FROM.get(id(st))
    return held[1] if held is not None and held[0]() is st else None


def events_or_read(log: EventLog, st: State) -> list:
    """The events folded into ``st``; only a State made elsewhere reads the log."""
    events = events_of(st)
    return view_events(log) if events is None else events


def _fold_signature(st: State) -> tuple | None:
    """The pre-read State signature, or None when reuse is unsafe/unneeded."""
    held = _FOLDED_FROM.get(id(st))
    return held[2] if held is not None and held[0]() is st else None


def missing_item_hint(reason: str, repo: Path) -> str:
    """``reason`` with, when it says `no such item` and the caller is NOT standing in the repo
    it asked, the repo ddflow looked in and `--repo` (DG-repo-hint-no-such-item). The repo is
    taken from the current directory, so an item of another repo -- asked from /tmp, or with a
    `--repo` somewhere else -- read as missing with nothing saying where it was looked for.
    A typo inside the project keeps the short answer, as does a reason that already has the
    hint."""
    if "no such item" not in reason or "--repo <path>" in reason:
        return reason
    root = Path(repo).resolve()
    has_project = (root / ".ddflow").exists()
    try:
        inside = Path.cwd().resolve().is_relative_to(root)
    except OSError:
        inside = False
    if has_project and inside:
        return reason
    where = f"the repo at {root}" if has_project else f"{root}, which holds no ddflow project"
    return (
        f"{reason}\n  (looked in {where}; a command works on the repo of the current "
        f"directory unless `--repo <path>` names another)"
    )


def _load(repo: Path, agent: str = "") -> tuple[EventLog, Config, State]:
    """`_load_fresh`, or this scope's earlier answer for the same project and agent."""
    scope = _SCOPE.get()
    # Inside a log view the State is the view's own, brought forward in place: it is never
    # held by the scope too (the scope's append hook would apply each event a second time).
    if scope is None or in_log_view():
        return _load_fresh(repo, agent)
    key = (str(Path(repo).resolve()), agent)
    held = scope.get(key)
    if held is not None:
        log, cfg, st, signature = held
        if _FOLLOW.get():
            # a following scope extends its State in place on this process's appends, so a
            # signature taken at fold time is stale by design: freshness is the lamport check
            if not _log_moved((log, cfg, st)):
                return log, cfg, st
        elif signature is not None and log.read_signature() == signature:
            # None means a live shard could not be stated: read again rather than claim the
            # old snapshot is current. Two consecutive unknown signatures are never a match.
            return log, cfg, st
    # Label the fold with the version captured BEFORE its read. A due tick or another lane
    # can append after the fold; storing a post-fold signature would hide that event forever.
    loaded = _load_fresh(repo, agent)
    scope[key] = (*loaded, _fold_signature(loaded[2]))
    return loaded


def _log_moved(held: tuple[EventLog, Config, State]) -> bool:
    """True when the log holds an event the held State has not seen (any writer, any process)."""
    log, _cfg, st = held
    with suppress(Exception):  # an unreadable log counts as moved: the caller refolds
        return log.highest_lamport() != st.last_lamport
    return True


def _open(repo: Path, agent: str = "") -> tuple[EventLog, Config, ID.AgentId]:
    """The config and the log, WITHOUT reading or folding the log.

    For a write that decides from a fold of its own, taken under the append lock (`update`):
    `_load` folds the whole log, then reads the shard marks, then ticks, and the caller folded
    again anyway (B-update-add-globs-slow). Same config-first identity resolution as
    `_load_fresh`, and the identity it resolved (the caller re-homes pre-upgrade leases with it). The
    recorded flow choices are NOT overlaid here: the caller applies `overlay` to the state it folds."""
    cfg = Config.load(repo)
    log, who = ID.open_log(repo, cfg, agent, bind_cfg=True)
    return log, cfg, who


def _read_state(log: EventLog) -> tuple[list, State]:
    """Every event of ``log`` and the State folded from them. Inside a `log_view` the view's,
    brought up to date: a reload under the events lock costs what was appended, not a replay
    of the whole log (Block-replay-remaining-doors)."""
    if in_log_view():
        state = view_state(log)
        return view_events(log), state
    events = log.read_all()
    return events, fold(events, strict=False)


#: The load that named this command's caller, kept for the command's own first `_load`:
#: (project, log settings, the load).
_FIRST: ContextVar[tuple[Path, LogConfig, HeldLoad] | None] = ContextVar(
    "ddflow_first_load", default=None
)


def forget_first_load() -> None:
    """Drop what an earlier command of this process left unused."""
    _FIRST.set(None)


def first_load(repo: Path, cfg: Config) -> State | None:
    """Read and fold the log to name the caller, and hand the same load to the command's first
    `_load` instead of a second one (PP-identity-one-load). None when a shard cannot be read:
    that is the command's own finding to report, naming the caller must not crash before it."""
    try:
        held = HeldLoad(EventLog(repo, "tree-identity", log_cfg=cfg.log))
    except OSError:
        return None
    _FIRST.set((Path(repo).resolve(), cfg.log, held))
    return held.as_read


def _take_first(repo: Path, cfg: Config, log: EventLog) -> tuple[list, State, tuple | None] | None:
    """(events, state, shard signature) of the load `first_load` made, brought up to now: a load
    takes seconds on a shared project, and another lane appends meanwhile. Taken once: the
    command changes its State (`localize`), so it is never handed out twice."""
    held = _FIRST.get()
    _FIRST.set(None)
    if held is None or held[:2] != (Path(repo).resolve(), cfg.log):
        return None
    if in_log_view():  # a write command (PP-write-carry-state): the view goes on with it
        follow(log, held[2])
        return None
    signature = log.read_signature()  # before the catch-up, as before any read
    now = held[2].as_of_now(log)
    if now is None:
        return None
    events, st, skipped = now
    log.skipped_lines = skipped
    seed_read(log.dir, signature, events, skipped)
    return events, st, signature


def _load_fresh(repo: Path, agent: str = "") -> tuple[EventLog, Config, State]:
    """Config FIRST, then the log — because the identity depends on the config.

    This used to be `EventLog(repo, agent)` with an empty `agent`, which falls to
    `default_agent_id()` and reads neither `DDFLOW_AGENT` nor `[agent].id`. The argv
    path resolved all four layers; this one resolved one. Same connection, same call,
    two identities, two shards.
    """
    cfg = Config.load(repo)
    # Resolved AND written back, exactly as `surfaces/context.Ctx` does. Resolving without
    # writing back is a third copy of the same drift: `config --explain` reported
    # `agent.id = ""  [default]` from this path while the argv path reported the value the
    # env var actually set (`identity.bind`: the layer that actually WON).
    # A tree-derived name reads its leases from a State. When the identity reads this project's
    # log (`_aliased` reads `cfg.root`'s), the log is read and folded ONCE, before the identity,
    # and that State is handed over instead of a second fold of the whole log (Be23b4ac523,
    # B392062475c). Another project's log keeps the identity's own read.
    # The signature is captured BEFORE the read so an append during ticks/read makes the next
    # scoped load miss.
    scoped = _SCOPE.get() is not None
    if cfg.root is None or Path(cfg.root).resolve() == Path(repo).resolve():
        tlog = EventLog(repo, "tree-identity", log_cfg=cfg.log)
        if (first := _take_first(repo, cfg, tlog)) is not None:
            events, st, signature = first
        else:
            signature = tlog.read_signature() if scoped else None
            events, st = _read_state(tlog)
        log, who = ID.open_log(repo, cfg, agent, bind_cfg=True, state=st)
        log.skipped_lines = (
            tlog.skipped_lines
        )  # of the read `st` comes from: the State has no trace
    else:
        log, who = ID.open_log(repo, cfg, agent, bind_cfg=True)
        signature = log.read_signature() if scoped else None
        events, st = _read_state(log)
    # The high-water mark of every shard rises with what this clone sees (Ba24a8d32ee): a later
    # shard with FEWER events is a loss `doctor` and `brief` name. Cheap, never raises.
    SM.observe(repo, log)
    # Leases this clone claimed under its pre-B190 bare id become its suffixed id's, HERE,
    # once -- so no holder comparison anywhere needs to know the old name (B205).
    if ID.rehome_pre_upgrade_leases(log, cfg, st, who.source):
        events, st = _read_state(log)
    # Workflow choices recorded in the log fill in wherever the config file is silent --
    # HERE, once, so every operation reads `cfg.flow.*` and sees the same answer.

    # Before anything below re-times a lease: the index takes this State as the log folds it.
    if not in_log_view():  # a view's State moves on: these events would not stay its own
        remember_events(st, events, signature)
    # A lease of ANOTHER clone is timed from when this clone first saw it renewed, not by the
    # claimant's wall clock (B5a6651cd8e). Here, once, like the overlay: every command's `st`.
    localize(st, log, time.time())
    overlay(cfg, st)
    _run_ticks(repo, log, cfg, st)
    return log, cfg, st


def _run_ticks(repo: Path, log: EventLog, cfg: Config, st: State) -> None:
    """Run the periodic work that is due (`services.ticks`): the adaptive-parallelism sample
    (B-af-sampler) and whatever else registered. Here, the ONE opportunistic call site,
    because every operation loads the project through `_load`: `next`, `brief`, `claim`
    and `heartbeat` tick without a daemon, and heartbeats already run every
    `lease.heartbeat_s` on every platform. Each tick is budgeted and throttled by the
    registry, writes only under the git-ignored `.ddflow/local/`, and never raises: a tick
    that cannot run costs this command nothing.
    """
    if not (Path(repo) / ".ddflow").is_dir():
        return
    try:
        from ..services import ticks as TK

        # Lazy for a State made elsewhere; the ordinary `_load` path already has the
        # events, so a due tick asks about that same version rather than reading again.
        events = events_of(st)
        if in_log_view():
            # The events of the State it is given, as below, in a list of its own: a tick runs
            # in a thread, which does not see this scope's view and would read the whole log.
            held = view_events(log)
            read_events = lambda: held  # noqa: E731
        else:
            read_events = log.read_all if events is None else lambda: events
        TK.run_due(TK.TickCtx(Path(repo), cfg, st, read_events))
    except Exception:
        return


def folded(log: EventLog) -> State:
    """The state of ``log`` as read now, with another clone's leases timed by when this clone
    saw them renewed (B5a6651cd8e) -- for a surface, which may not import the service."""
    return localize(fold(log.read_all(), strict=False), log, time.time())
