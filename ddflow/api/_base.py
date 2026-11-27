"""What every operation in this layer needs before it can answer anything.

Separate from `__init__` so a family module can import it without importing the
package that imports the family module. One file, one import edge, no cycle.
"""

from __future__ import annotations

import time
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from ..config import Config
from ..core.model import State, fold
from ..infra.log import EventLog, read_memo  # noqa: F401  (read_memo: the CLI executor's scope)
from ..services import identity as ID
from ..services import shardmarks as SM
from ..services.choices import overlay
from ..services.leaseclock import localize

#: The loads made inside one `load_scope`, by (project, agent); None outside any scope.
#: The fourth tuple element is the shard signature that State was folded from.
_SCOPE: ContextVar[dict[tuple[str, str], tuple[EventLog, Config, State, tuple | None]] | None] = (
    ContextVar("ddflow_load_scope", default=None)
)


@contextmanager
def load_scope() -> Iterator[None]:
    """Within it, `_load` of one project and agent folds the log ONCE and hands later
    callers the same (log, config, state) while the shard signature is unchanged. A writer
    in the burst makes the next `_load` re-read the appended tail through the ordinary
    validated reader. The scope is request-owned and cleared on exit, never a global cache."""
    token = _SCOPE.set({})
    try:
        yield
    finally:
        _SCOPE.reset(token)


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


def events_of(st: State) -> list | None:
    """The events ``st`` was folded from by `_load`, or None for a State made elsewhere."""
    held = _FOLDED_FROM.get(id(st))
    return held[1] if held is not None and held[0]() is st else None


def events_or_read(log: EventLog, st: State) -> list:
    """The events folded into ``st``; only a State made elsewhere reads the log."""
    events = events_of(st)
    return log.read_all() if events is None else events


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
    if scope is None:
        return _load_fresh(repo, agent)
    key = (str(Path(repo).resolve()), agent)
    held = scope.get(key)
    if held is not None:
        log, cfg, st, signature = held
        # None means a live shard could not be stated: read again rather than claim the
        # old snapshot is current. Two consecutive unknown signatures are never a match.
        if signature is not None and log.read_signature() == signature:
            return log, cfg, st
    # Label the fold with the version captured BEFORE its read. A due tick or another lane
    # can append after the fold; storing a post-fold signature would hide that event forever.
    loaded = _load_fresh(repo, agent)
    scope[key] = (*loaded, _fold_signature(loaded[2]))
    return loaded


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
    log, who = ID.open_log(repo, cfg, agent, bind_cfg=True)
    # Capture before the fold so an append during ticks/read makes the next scoped load miss.
    signature = log.read_signature() if _SCOPE.get() is not None else None
    events = log.read_all()
    st = fold(events, strict=False)
    # The high-water mark of every shard rises with what this clone sees (Ba24a8d32ee): a later
    # shard with FEWER events is a loss `doctor` and `brief` name. Cheap, never raises.
    SM.observe(repo, log)
    # Leases this clone claimed under its pre-B190 bare id become its suffixed id's, HERE,
    # once -- so no holder comparison anywhere needs to know the old name (B205).
    if ID.rehome_pre_upgrade_leases(log, cfg, st, who.source):
        events = log.read_all()
        st = fold(events, strict=False)
    # Workflow choices recorded in the log fill in wherever the config file is silent --
    # HERE, once, so every operation reads `cfg.flow.*` and sees the same answer.

    # A lease of ANOTHER clone is timed from when this clone first saw it renewed, not by the
    # claimant's wall clock (B5a6651cd8e). Here, once, like the overlay: every command's `st`.
    localize(st, log, time.time())
    remember_events(st, events, signature)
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
        read_events = log.read_all if events is None else lambda: events
        TK.run_due(TK.TickCtx(Path(repo), cfg, st, read_events))
    except Exception:
        return


def folded(log: EventLog) -> State:
    """The state of ``log`` as read now, with another clone's leases timed by when this clone
    saw them renewed (B5a6651cd8e) -- for a surface, which may not import the service."""
    return localize(fold(log.read_all(), strict=False), log, time.time())
