"""Start a pty supervisor from its spec file (RS-pty-supervisor): `python -m ddflow.services.ptysup <spec>`.

Reads the spec, opens the lane's io log (`services/lane_iolog`: redacted, bounded, hash-chained),
forks the lane's command on a fresh pty, binds the private socket, writes ``state.json`` and serves
until the lane ends. With ``--daemonize`` the process forks first and the parent returns at once,
so a launcher that does not wait for it leaves no zombie behind. A supervisor that cannot start
writes ``state.json`` with status ``failed`` and the reason (the launcher reads it) and exits 1;
when a live supervisor serves the lane already, that one's state is left alone.
"""

from __future__ import annotations

import contextlib
import json
import signal
import sys
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

from ...adapters import fsio
from ...adapters import fsio_beneath as FB
from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.duplex import NOBODY, Listener
from ...adapters.env import DEFAULT as ENV
from ...adapters.proc import current_pid
from ...config import Config
from ...config_sections.pty_sup import PtySupConfig
from ...infra.log import EventLog
from .. import lane_iolog as IO
from .. import lane_iolog_view as IV
from . import spec as SP
from . import wiring
from .server import Supervisor
from .wiring import Ports

#: Variables every lane gets without naming them: where programs live, who the user is, the locale.
BASE_ENV = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "SHELL",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
)
DEFAULT_TERM = "xterm-256color"
#: What a start can fail with: a command that cannot run, a path or socket that cannot be made, a bad spec.
_START_FAILURES = (OSError, ValueError, TypeError, KeyError, RuntimeError)


def settings_of(cfg: Config, spec: SP.Spec) -> PtySupConfig:
    """`[pty_sup]` as the launcher saw it (the spec carries the values) over this process's own."""
    known = {f.name for f in fields(PtySupConfig)}
    return replace(cfg.pty_sup, **{k: v for k, v in spec.settings.items() if k in known})


def child_env(spec: SP.Spec, env: dict[str, str]) -> dict[str, str]:
    """The environment of the lane's command: the base names, the named ones, then the literal ones."""
    out = {k: env[k] for k in BASE_ENV if k in env}
    out["TERM"] = DEFAULT_TERM
    out.update({k: env[k] for k in spec.env_names if k in env})
    out.update(spec.fixed_env)
    return out


def _state(sup: Supervisor | None, spec: SP.Spec, work: Path, folder: int, **extra: Any) -> None:
    """Write ``state.json``: what a reader needs when the supervisor is not answering. ``folder`` is
    the ``pty`` folder that its socket was put in (`_place`): one that was deleted is not made again, and one
    that is at its path since is another supervisor's."""
    if sup is not None and sup.lost():
        return
    pid = current_pid()
    data: dict[str, Any] = {
        "lane": spec.lane,
        "supervisor_pid": pid,
        "supervisor_start": SP.pid_start(pid),
        "owner": spec.owner,
        "epoch": spec.epoch,
        "socket": str(SP.socket_path(work)),
    }
    if sup is not None:
        data.update(
            status="exited" if sup.ended else "running",
            child_pid=sup.session.process_id(),
            started=sup.started,
            ended=sup.ended,
            exit_code=sup.exit_code,
            signal=sup.exit_signal,
            owner=sup.owner,
            epoch=sup.epoch,
            log_head=list(sup.io.head()) if sup.io is not None else [0, ""],
            clients=len([c for c in sup.clients.values() if c.attached]),
        )
    data.update(extra)
    with contextlib.suppress(OSError):
        raw = json.dumps(data, indent=1, sort_keys=True) + "\n"
        FB.write_beneath(folder, SP.STATE, raw.encode())


def _redirect(work: Path, ports: Ports) -> None:
    """The daemon's stdio: stdin from /dev/null, stdout and stderr on the supervisor log."""
    log = fsio.open_append_nofollow(SP.folder(work) / SP.LOG, 0o600)
    ports.detach.redirect(log)
    fsio.close_fd(log)


def _open_log(spec: SP.Spec, cfg: Config, secrets: tuple[str, ...]) -> tuple[Any, str]:
    """(the io log or None, why none): the lane runs either way, with the reason in its state."""
    if not cfg.lane_io.enabled:
        return None, "the io log is off ([lane_io] enabled = false): output is drained and not kept"
    want = IO.spec_for(
        Path(spec.repo), cfg, spec.lane, owner=spec.owner, epoch=spec.epoch, secrets=secrets
    )
    if not isinstance(want, IO.Spec):
        return None, f"io log not kept: {want.reason}" if isinstance(
            want, IO.Refused
        ) else "no io log"
    got = IO.open_log(want)
    if isinstance(got, IO.Refused):
        return None, f"io log not kept: {got.reason}"
    return got, ""


def _anchor_hook(cfg: Config, spec: SP.Spec, io: Any, every: float) -> Any:
    """Record the log head in the committed event log while frames arrive (see ``[pty_sup]
    anchor_interval_s``); the note function (the end of the lane writes the last one), or None."""
    try:
        log = EventLog(Path(spec.repo), spec.lane, log_cfg=cfg.log)
    except (OSError, ValueError):
        return None

    def note(seq: int, digest: str) -> None:
        with contextlib.suppress(Exception):
            log.append(
                "session.note",
                spec.item,
                {
                    "text": IV.anchor_text(spec.lane, seq, digest, CLOCK.wall()),
                    "item": spec.item,
                    "source": IV.ANCHOR_SOURCE,
                },
            )

    io.set_anchor(note, every)
    return note


def serve(spec_path: Path, *, daemonize: bool = False, ports: Ports | None = None) -> int:
    """Run the supervisor of ``spec_path``; the lane's exit code, or 1 when it could not start.
    ``ports`` are the adapters it runs on (default: `wiring.defaults`)."""
    ports = ports if ports is not None else wiring.defaults()
    spec = SP.read_spec(spec_path)
    work = spec_path.parent.parent
    if isinstance(spec, str):
        sys.stderr.write(f"ddflow pty supervisor: {spec}\n")
        return 1
    if daemonize and not ports.detach.detach():
        return 0
    if daemonize:
        _redirect(work, ports)
    try:
        # One that is just ending is waited for, within the time the launcher waits for this start.
        with fsio.file_lock(work / SP.ALIVE, float(spec.settings.get("start_timeout_s", 2)) / 2):
            return _serve_or_say(spec, work, ports)
    except fsio.LockTimeout:  # the state is the other one's: the launcher quotes this log instead
        sys.stderr.write(
            f"ddflow pty supervisor: another supervisor of lane {spec.lane} is still running. When its "
            "folder was deleted, it ends once nobody has been attached to it for "
            "[pty_sup].stop_grace_s\n"
        )
    except _START_FAILURES as exc:  # the lock cannot be had by anybody
        _failed(spec, work, ports, f"{type(exc).__name__}: {exc}")
    return 1


def _serve_or_say(spec: SP.Spec, work: Path, ports: Ports) -> int:
    """`_serve`; a start that fails says why in the state file, which the launcher reads. Whoever writes
    the state holds the lane's lock."""
    try:
        return _serve(spec, work, ports)
    except _START_FAILURES as exc:
        _failed(spec, work, ports, f"{type(exc).__name__}: {exc}")
        return 1


def _failed(spec: SP.Spec, work: Path, ports: Ports, why: str) -> None:
    """Say why the start failed: on stderr, and in the state file, unless that is a live supervisor's
    (one from before there was a lock, which has its socket before it writes its state)."""
    sys.stderr.write(f"ddflow pty supervisor: {why}\n")
    if _served(work, ports) or _others(SP.read_state(work)):
        return
    with contextlib.suppress(OSError):
        folder = FB.open_folder(SP.folder(work))
        try:
            _state(None, spec, work, folder, status="failed", reason=why[:500])
        finally:
            FB.close_fd(folder)


def _served(work: Path, ports: Ports) -> bool:
    """Whether somebody may be at the lane's socket: False only when it is known that nobody is."""
    try:
        ports.endpoint.connect(str(SP.socket_path(work)), 0.5).close()
    except OSError as exc:
        return exc.errno not in NOBODY
    return True


def _others(state: dict[str, Any] | None) -> bool:
    """Whether a state is a live supervisor's other than this one's."""
    return SP.supervisor_alive(state) and (state or {}).get("supervisor_pid") != current_pid()


def _serve(spec: SP.Spec, work: Path, ports: Ports) -> int:
    loaded = Config.load(Path(spec.repo))
    cfg = replace(loaded, pty_sup=settings_of(loaded, spec))
    env = ENV.snapshot()
    secrets = tuple(env[n] for n in spec.secret_names if env.get(n))
    io, note = _open_log(spec, cfg, secrets)
    note_head = (
        _anchor_hook(cfg, spec, io, float(cfg.pty_sup.anchor_interval_s))
        if io is not None
        else None
    )
    asked: list[str] = []  # a stop that arrives before the supervisor exists is kept, not lost
    holder: list[Supervisor] = []
    ports.detach.handle_stop(lambda why: holder[0].note_stop(why) if holder else asked.append(why))
    session = ports.pty.spawn(
        spec.argv,
        cwd=spec.cwd or None,
        env=child_env(spec, env),
        rows=int(cfg.pty_sup.rows),
        cols=int(cfg.pty_sup.cols),
    )
    try:
        listener, folder = _place(ports, work)
    except OSError:
        _abandon(
            session, float(cfg.pty_sup.stop_grace_s)
        )  # no socket, no supervisor: the lane is not left unattended
        raise
    try:
        sup = Supervisor(
            spec=spec,
            cfg=cfg,
            work_dir=work,
            session=session,
            listener=listener,
            poller=ports.poller,
            clock=ports.clock,
            io=io,
            on_state=lambda s: _state(s, spec, work, folder, io_note=note),
        )
        holder.append(sup)
        if asked:
            sup.note_stop(asked[0])
        _state(sup, spec, work, folder, io_note=note)
        code = sup.run()
    except _START_FAILURES:  # nobody looks after the lane from here on, and its place is free
        _abandon(session, float(cfg.pty_sup.stop_grace_s))
        raise
    finally:
        listener.close()
        session.close()
        if io is not None:
            if note_head is not None:
                seq, h = io.head()
                if seq:
                    note_head(seq, h)
            io.close()
        FB.close_fd(folder)
    return code


def _place(ports: Ports, work: Path) -> tuple[Listener, int]:
    """The listener on the lane's socket and the open folder it is in, where the state goes: opened
    after it and seen to hold it, so they are the same one whatever was deleted meanwhile."""
    listener = ports.endpoint.listen(str(SP.socket_path(work)))
    try:
        folder = FB.open_folder(SP.folder(work))
        if (here := listener.reachable()) is not True:
            FB.close_fd(folder)
            why = "was replaced" if here is False else "could not be looked at"
            raise FileNotFoundError(f"{SP.folder(work)} {why} while the lane started")
    except OSError:
        listener.close()
        raise
    return listener, folder


def _abandon(session: Any, wait_s: float) -> None:
    """Kill a child that has no supervisor and wait (at most ``wait_s``) for it to be reaped."""
    session.signal_group(signal.SIGKILL)
    session.close()
    end = CLOCK.monotonic() + wait_s
    while session.poll() is None and CLOCK.monotonic() < end:
        CLOCK.sleep(0.02)
