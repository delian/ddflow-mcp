"""`ddflow lanes pty <lane>`: the pty supervisor of a lane (RS-pty-supervisor).

One view, several acts chosen by what is given: ``cmd`` starts a supervisor running that command (a
person at a shell: the command line is split into an argv list, never run through a shell), ``text``
sends it to the lane's terminal (a carriage return is added when it ends without a line break),
``kind`` is ``stop`` (SIGTERM, then SIGKILL after the grace), ``redraw`` (SIGWINCH) or ``status``;
``attach`` runs an interactive session on the caller's terminal (command line only). With nothing
given it reports the supervisor's state and the newest frames of the lane's io log within a token
budget. Every act is checked against the lane's owner and epoch first (a fenced control session is
refused here and again by the supervisor), and none of them blocks: each socket call is bounded by
``[pty_sup]`` timeouts.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..config import Config
from ..core import outcome as O
from ..services import forbidden_runners as FR
from ..services import lane_iolog as IO
from ..services import lane_iolog_view as IV
from ..services.lanes.safe import safe
from ..services.ptysup import client as CL
from ..services.ptysup import ident as ID
from ..services.ptysup import launch as LA
from ..services.ptysup import spec as SP
from .lanes_owner import wire_shape

KIND = "lanes.pty"
NO_ARGS: Mapping[str, Any] = {}
#: The `kind` values of the view; anything else is refused with this list.
ACTS = ("status", "send", "stop", "redraw")


def _shape(lane: str, text: str, pty: dict[str, Any] | None = None) -> dict[str, Any]:
    return wire_shape(view="pty", lane=lane, text=text, log={"pty": pty or {}})


def _state_line(st: dict[str, Any]) -> str:
    who = ", ".join(f"{c['name']}({c['mode']})" for c in st.get("clients", [])) or "none"
    ended = (
        f"; exit {st.get('exit_code')}"
        if st.get("state") == "exited" and st.get("exit_code") is not None
        else ""
    )
    if st.get("state") == "exited" and st.get("signal"):
        ended = f"; killed by signal {st['signal']}"
    return (
        f"pty {st.get('state')}: child pid {st.get('child_pid')}{ended}; owner {safe(str(st.get('owner') or '-'))} "
        f"epoch {st.get('epoch')}; {st.get('rows')}x{st.get('cols')}; writer {safe(str(st.get('writer') or '-'))}; "
        f"attached: {safe(who)}; output {st.get('out_bytes')} bytes, log seq {st.get('log', {}).get('seq', 0)}"
    )


def lanes_pty(
    repo: Path, lane: str, args: Mapping[str, Any] = NO_ARGS, *, agent: str = ""
) -> O.Outcome:
    """The view: dispatch on the arguments (see the module text). ``args``: cmd, text, kind, attach, tail, max_tokens."""
    repo = Path(repo)
    if not lane.strip():
        return O.failed(
            KIND,
            "a lane name is required: `ddflow lanes pty <lane>`",
            **_shape("", "a lane name is required"),
        )
    cfg = Config.load(repo)
    work, why = LA.work_dir(repo, cfg, lane)
    if work is None:
        return O.failed(KIND, why, **_shape(lane, why))
    kind = str(args.get("kind") or "").strip().lower()
    if kind and kind not in ACTS:
        msg = f"kind {safe(kind)[:20]!r} is not one of {', '.join(ACTS)}"
        return O.failed(KIND, msg, **_shape(lane, msg))
    name = agent or "ddflow"
    if why := _ambiguous(args, kind):
        return O.failed(KIND, why, **_shape(lane, why))
    if args.get("cmd"):
        if why := FR.refused(str(args["cmd"]), cfg, agent=agent, cwd=repo):
            return O.refused(KIND, why, **_shape(lane, why))
        return _start(repo, cfg, lane, str(args["cmd"]), name)
    sock = SP.socket_path(work)
    if args.get("attach"):
        return _attach(repo, cfg, lane, sock, name)
    if args.get("text") and kind in ("", "send"):
        return _send(repo, cfg, lane, sock, str(args["text"]), name)
    if kind in ("stop", "redraw"):
        return _control(repo, cfg, lane, sock, kind, name)
    return _status(repo, cfg, lane, work, args)


def _ambiguous(args: Mapping[str, Any], kind: str) -> str:
    """Why the arguments name more than one act, or an act without what it needs ('' when they do not)."""
    acts = [
        n
        for n, on in (
            ("cmd", args.get("cmd")),
            ("attach", args.get("attach")),
            ("text", args.get("text")),
            ("kind=" + kind, kind in ("stop", "redraw")),
        )
        if on
    ]
    if len(acts) > 1:
        return f"one act at a time: {' and '.join(acts)} were both given"
    if kind == "send" and not args.get("text"):
        return "kind=send needs text"
    return ""


def _call_s(cfg: Config) -> float:
    return float(cfg.pty_sup.call_timeout_s)


def _hello(repo: Path, cfg: Config, lane: str, name: str, mode: str) -> CL.Hello | O.Outcome:
    got = ID.hello_for(repo, cfg, lane, name=name, mode=mode)
    if isinstance(got, str):
        return O.refused(KIND, got, **_shape(lane, got))
    return got


def _start(repo: Path, cfg: Config, lane: str, cmd: str, name: str) -> O.Outcome:
    try:
        argv = shlex.split(cmd)
    except ValueError as exc:
        return O.failed(
            KIND,
            f"cannot split the command: {exc}",
            **_shape(lane, f"cannot split the command: {exc}"),
        )
    hello = _hello(repo, cfg, lane, name, "rw")
    if isinstance(hello, O.Outcome):
        return hello
    got = LA.start(
        repo,
        cfg,
        lane,
        argv,
        cwd=str(repo),
        env_names=list(cfg.lanes.pass_env),
        owner=hello.owner,
        epoch=hello.epoch,
    )
    if not got.ok:
        return O.failed(KIND, got.reason, **_shape(lane, got.reason))
    pid = got.state.get("supervisor_pid")
    text = f"lane {safe(lane)} runs under a pty supervisor (pid {pid}, {got.unit.get('unit', '?')}); attach with `ddflow lanes pty {safe(lane)} --attach`"
    return O.ok(KIND, **_shape(lane, text, got.state))


def _status(repo: Path, cfg: Config, lane: str, work: Path, args: Mapping[str, Any]) -> O.Outcome:
    live = CL.status(SP.socket_path(work), _call_s(cfg))
    state = live.status if live.ok else SP.read_state(work)
    folder = work
    head = ""
    if state is None:
        has_log = any(p.exists() for p in IO.segment_paths(folder))
        msg = f"lane {safe(lane)} has no pty supervisor" + (
            " (its io log is there: `ddflow lanes log`)" if has_log else ""
        )
        return O.nothing(KIND, msg, **_shape(lane, msg))
    if live.ok:
        head = _state_line(live.status)
    else:
        why = (
            "the supervisor is not running"
            if state.get("status") == "exited"
            else f"the supervisor is gone ({live.reason})"
        )
        head = f"{why}; last state: {state.get('status')}, exit {state.get('exit_code')}, signal {state.get('signal')}"
    io = cfg.lane_io
    body = IV.render(
        folder, lane, tail=int(args.get("tail") or io.tail), max_tokens=int(args.get("max_tokens") or io.max_tokens),
        current_epoch=int(state.get("epoch") or 0), read_bytes=int(io.read_max_bytes),
    )  # fmt: skip
    note = f"\n[{state['io_note']}]" if state.get("io_note") else ""
    return O.ok(KIND, **_shape(lane, f"{head}{note}\n{body}", dict(state)))


def _send(repo: Path, cfg: Config, lane: str, sock: Path, text: str, name: str) -> O.Outcome:
    hello = _hello(repo, cfg, lane, name, "rw")
    if isinstance(hello, O.Outcome):
        return hello
    data = text if text.endswith(("\n", "\r")) else text + "\r"
    got = CL.send(sock, hello, data.encode("utf-8"), _call_s(cfg))
    if not got.ok:
        return O.refused(KIND, got.reason, **_shape(lane, got.reason))
    return O.ok(
        KIND,
        **_shape(lane, f"sent {len(data.encode('utf-8'))} bytes to lane {safe(lane)}", got.status),
    )


def _control(repo: Path, cfg: Config, lane: str, sock: Path, kind: str, name: str) -> O.Outcome:
    hello = _hello(repo, cfg, lane, name, "ctl")
    if isinstance(hello, O.Outcome):
        return hello
    got = (
        CL.signal_lane(sock, hello, "STOP", _call_s(cfg))
        if kind == "stop"
        else CL.redraw(sock, hello, _call_s(cfg))
    )
    if not got.ok:
        return O.refused(KIND, got.reason, **_shape(lane, got.reason))
    msg = (
        f"lane {safe(lane)}: stop requested (SIGTERM, then SIGKILL after {cfg.pty_sup.stop_grace_s:g}s)"
        if kind == "stop"
        else f"lane {safe(lane)}: redraw requested"
    )
    return O.ok(KIND, **_shape(lane, msg, got.status))


def _attach(repo: Path, cfg: Config, lane: str, sock: Path, name: str) -> O.Outcome:
    hello = _hello(repo, cfg, lane, name, "rw")
    if isinstance(hello, O.Outcome):
        return hello
    got = CL.attach(
        sock, hello, stdin=0, stdout=1, detach_key=str(cfg.pty_sup.detach_key), timeout=_call_s(cfg)
    )
    if not got.ok:
        return O.refused(KIND, got.reason, **_shape(lane, got.reason))
    return O.ok(
        KIND, **_shape(lane, f"\r\nlane {safe(lane)}: {got.reason or 'detached'}", got.status)
    )
