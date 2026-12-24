"""The controller registry as the surfaces use it (CM-ctl-wiring).

A call that wrote registers its control session and records a sign of life; a read-only call
appends nothing. `services.controllers` decides what a record says; this module observes the
caller, throttles from a local sidecar and answers `ddflow lanes controllers|retire|handoff`."""

from __future__ import annotations

import contextlib
import contextvars
import json
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.digest import content_digest
from ..adapters.fsio import replace_text
from ..adapters.proc import current_pid
from ..config import Config
from ..core import outcome as O
from ..infra import paths as PATHS
from ..infra import procowner as PO
from ..services import controllers as CT
from ..services import identity as ID
from ..services.clientharness import harness_of
from ..services.lanes import owner as OW
from ..services.logview import view_events
from .waves_auto import appender, own_appends

#: Where the throttle remembers what it last recorded, from the repository root (git-ignored).
SIDECAR = Path(".ddflow") / "local" / "controllers.json"
_SIDECAR_KEPT = 64  # entries, newest kept: one per (controller, lane) seen on this machine
_ENTRY_FIELDS = 2  # [stamp, facts]
_SCOPE = contextvars.ContextVar("ddflow_controllers_scope", default=None)
#: The MCP client of the call being served: a view or a retire inside it is that connection's.
_CLIENT: contextvars.ContextVar[Mapping[str, Any] | None] = contextvars.ContextVar(
    "ddflow_controllers_client", default=None
)
_CONNECTION: contextvars.ContextVar[str] = contextvars.ContextVar(
    "ddflow_controller_connection", default=""
)


def _connection() -> str:
    """An id for this server process's connection, for a client with no session of its own."""
    pid = current_pid()
    return f"{PO.boot_id()}:{pid}:{PO.proc_start(pid)}"


def connection_id(declared: str = "") -> str:
    """The connection's name: ``declared`` by the process that holds it open (a server that
    hands a call to another process, a shim before its workers), else this call's, else this
    process's own."""
    return declared or _CONNECTION.get() or _connection()


def _binding(cfg: Config, log: Any, client: Mapping[str, Any] | None) -> CT.Binding | None:
    """What binds the caller's controller id; None for a person at a shell."""
    client = client or _CLIENT.get()
    return CT.bind(
        OW.current_instance(cfg),
        clone=log.clone_id(),
        harness=harness_of(client or {}),
        lane=log.agent_id,
        connection=connection_id() if client else "",
        role=cfg.controllers.role,
    )


def _sidecar(path: Path) -> dict[str, Any]:
    """The throttle's entries; anything not ``[stamp, facts]`` is a miss, not a failure."""
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(got, dict):
        return {}
    return {
        k: v
        for k, v in got.items()
        if isinstance(v, list) and len(v) == _ENTRY_FIELDS and isinstance(v[0], int | float)
    }


def _save(path: Path, seen: dict[str, Any]) -> None:
    newest = sorted(seen.items(), key=lambda kv: kv[1][0])[-_SIDECAR_KEPT:]
    path.parent.mkdir(parents=True, exist_ok=True)
    replace_text(path, json.dumps(dict(newest)), fsync=False)


def _facts(b: CT.Binding) -> str:
    """A digest of what would make a heartbeat due at once: another process life or harness."""
    pid = (b.pidns, b.pid, b.start) if b.source == "harness" else ()
    return content_digest(repr((b.boot_id, b.host, b.harness, pid)), errors="surrogatepass")[:12]


def _touch(
    repo: Path,
    cfg: Config | None,
    log: Any,
    agent: str,
    client: Mapping[str, Any] | None,
    via: str,
) -> CT.Controller | None:
    cfg = cfg or Config.load(repo)
    # The worktree's own ddflow (code under test) must not write its feature's events
    # into the live shared log (Bf4eaec64a6).
    if not cfg.controllers.record or PATHS.running_from_linked_worktree_against(repo):
        return None
    log = log or ID.open_log(repo, cfg, agent)[0]
    b = _binding(cfg, log, client)
    if b is None:
        return None
    path, every = log.root / SIDECAR, cfg.controllers.heartbeat_s
    key, facts, now = f"{CT.controller_id(b)} {b.lane}", _facts(b), CLOCK.wall()
    seen = _sidecar(path)
    last = seen.get(key)
    if last and last[1] == facts and 0 <= now - last[0] < every:  # a stepped-back clock: due
        return None
    got = CT.beat(
        log, b, every_s=every, via=via, clock=CLOCK, lanes_kept=cfg.controllers.lanes_kept
    )
    seen[key] = [now, facts]
    _save(path, seen)
    return got


def touch(
    repo: Path,
    *,
    cfg: Config | None = None,
    log: Any = None,
    agent: str = "",
    client: Mapping[str, Any] | None = None,
    via: str,
) -> CT.Controller | None:
    """Register the caller's controller, or record its sign of life; None when nothing was
    read or written. Never raises: a registry is never a reason for a command to fail."""
    with contextlib.suppress(Exception):  # the command's own result stands
        return _touch(repo, cfg, log, agent, client, via)
    return None


def _forget(log: Any, cid: str) -> None:
    """Drop a retired controller from the throttle, so its next writing call registers again."""
    path = log.root / SIDECAR
    seen = _sidecar(path)
    with contextlib.suppress(OSError):  # a cache: the recorded retire or hand-off stands
        _save(path, {k: v for k, v in seen.items() if not k.startswith(f"{cid} ")})


@contextlib.contextmanager
def beating(
    repo: Path,
    cfg: Config,
    log: Any,
    *,
    client: Mapping[str, Any] | None = None,
    connection: str = "",
    via: str = "cli",
) -> Iterator[None]:
    """Around a command: when it appended events, register or beat its controller."""
    counter = None
    with contextlib.suppress(Exception):  # an identity that cannot be derived records nothing
        if cfg.controllers.record:
            counter = own_appends(
                log.root,
                appender(log),
                counts=lambda ev: not ev.kind.startswith("controller."),
                scope=_SCOPE,
            )
    served, held = _CLIENT.set(client), _CONNECTION.set(connection)
    try:
        if counter is None:
            yield
            return

        def record() -> object:
            return touch(repo, cfg=cfg, log=log, client=client, via=via)

        with counter as appended:
            announced = CT.ANNOUNCE.set(record)  # an ask never precedes its asker's record
            try:
                yield
            finally:  # a command that wrote and then failed was still active
                CT.ANNOUNCE.reset(announced)
                if appended[0]:
                    record()
    finally:
        _CLIENT.reset(served)
        _CONNECTION.reset(held)


def scope_of(ctx: Any):
    """`beating` for a CLI context, or nothing without one."""
    try:
        return beating(ctx.repo, ctx.cfg, ctx.log)
    except AttributeError:
        return contextlib.nullcontext()


def scope_for(
    repo: Path,
    agent: str = "",
    client: Mapping[str, Any] | None = None,
    connection: str = "",
):
    """`beating` for the MCP server, which holds no config or log yet."""
    with contextlib.suppress(Exception):  # a project that cannot load runs the call as before
        cfg = Config.load(repo)
        log = ID.open_log(repo, cfg, agent)[0]
        return beating(repo, cfg, log, client=client, connection=connection, via="mcp")
    return contextlib.nullcontext()


def _caller(repo: Path, agent: str) -> tuple[Config, Any, str]:
    """(config, log, the caller's controller id or "")."""
    cfg = Config.load(repo)
    log = ID.open_log(repo, cfg, agent)[0]
    b = _binding(cfg, log, None)
    return cfg, log, CT.controller_id(b) if b else ""


def _standing(cfg: Config, log: Any) -> tuple[dict[str, CT.Controller], str]:
    """(the registry, the caller's controller id or "")."""
    known = CT.registry(view_events(log), lanes_kept=cfg.controllers.lanes_kept)
    b = _binding(cfg, log, None)
    return known, CT.controller_id(b) if b else ""


def standing(cfg: Config, log: Any) -> tuple[dict[str, CT.Controller], str]:
    """(the registry, the caller's controller id or ""): what a scope decision asks of it."""
    return _standing(cfg, log)


def caller_harness(cfg: Config, log: Any) -> str:
    """The coding agent the caller is, as its controller binding tells it (the process, else an
    MCP client's name); "" when it cannot be told."""
    b = _binding(cfg, log, None)
    return b.harness if b else ""


def whose_agents(cfg: Config, log: Any, agents: Iterable[str]) -> dict[str, str]:
    """{agent: whose it is} for those the registry knows; one read of the log for them all."""
    wanted = set(agents)
    if not wanted or not cfg.controllers.record:
        return {}
    known, mine = _standing(cfg, log)
    return {a: w for a in wanted if (w := CT.whose(known, a, mine))}


def users_own(
    cfg: Config, log: Any, askers: Iterable[str], *, for_caller: bool = True
) -> dict[str, str]:
    """{asker: controller id} of the askers whose own user answers them (`CT.keeps_asks`): no
    other session relays those. ``for_caller``: the reader is the caller, whose own session's
    asks are not left out; False for a text anyone may read later."""
    wanted, quiet = set(askers), cfg.controllers.user_asks_s
    if not wanted or quiet <= 0:
        return {}
    known, mine = _standing(cfg, log)
    now = CLOCK.wall()
    reader = mine if for_caller else ""
    got = {a: CT.keeps_asks(known, a, reader, now=now, quiet_s=quiet) for a in wanted}
    return {a: c.id for a, c in got.items() if c is not None}


def _row(c: CT.Controller, mine: str, now: float) -> dict[str, Any]:
    return {
        "id": c.id,
        "mine": c.id == mine,
        "state": c.state,
        "role": c.role,
        "harness": c.harness,
        "source": c.source,
        "ref": c.ref,
        "host": c.host,
        "lanes": list(c.lanes),
        "seen_age_s": max(0, int(now - c.seen_at)),
        "successor": c.successor,
    }


def _line(r: dict[str, Any]) -> str:
    who = "mine" if r["mine"] else "peer"
    over = f" -> {r['successor']}" if r["successor"] else ""
    return (
        f"{r['id']}  {who}  {r['state']}{over}  {r['role']}  {r['harness'] or '?'}  "
        f"{r['ref']}  seen {r['seen_age_s']}s ago  lanes: {', '.join(r['lanes']) or '-'}"
    )


def controllers_view(repo: Path, *, agent: str = "", show_all: bool = False) -> O.Outcome:
    """The controllers on record; ``show_all`` lists the ended and handed-off ones too."""
    cfg, log, mine = _caller(repo, agent)
    now = CLOCK.wall()
    known = CT.registry(view_events(log), lanes_kept=cfg.controllers.lanes_kept)
    shown = [c for c in known.values() if show_all or c.state == "running"]
    shown.sort(key=lambda c: (c.id != mine, -c.seen_at))
    rows = [_row(c, mine, now) for c in shown[: None if show_all else cfg.output.max_rows]]
    text = "\n".join(_line(r) for r in rows) or "no controller on record"
    if len(shown) > len(rows):
        text += f"\n... {len(shown) - len(rows)} more (all=true)"
    return O.ok("lanes", view="controllers", controllers=rows, text=text)


def _leave(repo: Path, agent: str, to: str | None, reason: str) -> O.Outcome:
    """End the caller's own controller, or hand it to ``to``. Never anyone else's."""
    view = "retire" if to is None else "handoff"
    cfg, log, mine = _caller(repo, agent)
    known = CT.registry(view_events(log), lanes_kept=cfg.controllers.lanes_kept)
    if mine not in known:
        return O.refused("lanes", "this session is no controller on record", view=view, text="")
    bounds = {
        "reason": reason,
        "reason_chars": cfg.controllers.reason_chars,
        "lanes_kept": cfg.controllers.lanes_kept,
    }
    try:
        got = CT.end(log, mine, **bounds) if to is None else CT.hand_off(log, mine, to, **bounds)
    except CT.RegistryError as exc:
        return O.refused("lanes", str(exc), view=view, text="")
    _forget(log, mine)
    if got is None:
        return O.nothing("lanes", f"{mine} is already over", view=view, text="")
    return O.ok("lanes", view=view, controller=got.id, text=f"{got.id} {got.state}")


def retire(repo: Path, *, reason: str = "", agent: str = "") -> O.Outcome:
    """`lanes retire`: this control session is over."""
    return _leave(repo, agent, None, reason)


def handoff(repo: Path, to: str, *, reason: str = "", agent: str = "") -> O.Outcome:
    """`lanes handoff <id>`: this control session passes its role to a running one."""
    return _leave(repo, agent, to, reason)
