"""The ``process-headless`` lane driver: a coding agent run as one unattended child process.

Covers ``claude -p``, ``codex exec``, ``gemini -p``, ``kimi``, ``dsh headless``, ``opencode run``:
anything whose launch is an argv template and whose output is a JSON-lines stream. Built from
the engines: E4 renders the argv, E5 maps stdout to canonical events, E6 detects a usage limit.
It can interrupt and stop; it cannot steer a running process (the prompt is the argv), so
``steer`` is ``unavailable`` rather than a restart in disguise.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import threading
from collections import deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..adapters.lanes import NO_RESULT_DETAIL
from ..infra import fsio, proc
from ..infra import git as G
from . import lane_iolog as IO
from .approvals._harness_scan import OPERATOR_HOME_ENV, operator_home
from .ci.suite_scope import NO_EXPAND, systemd_available
from .engines import limit_detect, render_argv, stream_map
from .engines.safety import DEFAULT, EngineError
from .hoststate import HOST_STATE_ENV, state_home
from .lane_driver import (
    Lane,
    LaneEvent,
    LaneStatus,
    LaunchSpec,
    Result,
    failed,
    ok,
    register_transport,
    unavailable,
)

TRANSPORT = "process-headless"
SECRET_MIN = 6  #: values shorter than this are not worth redacting (and would mangle text)
STDERR_TAIL = 4096
#: git config key -> the variables that carry it into a lane whose HOME hides the launcher's file
IDENTITY_ENV = (
    ("user.name", ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME")),
    ("user.email", ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL")),
)


@dataclass
class _Run:
    id: str
    spec: LaunchSpec
    popen: object
    capabilities: frozenset[str]
    transport: str = TRANSPORT
    secrets: tuple[str, ...] = field(default=(), repr=False)
    private: list[Path] = field(default_factory=list)
    unit: str = ""
    cond: threading.Condition = field(default_factory=threading.Condition, repr=False)
    buf: deque = field(default_factory=deque, repr=False)
    stderr: deque = field(default_factory=lambda: deque(maxlen=STDERR_TAIL), repr=False)
    seq: int = 0
    seen: set = field(default_factory=set)
    session: str = ""
    skipped: int = 0
    unread: int = 0  #: stdout lines no stream rule read since the newest event, in stream order
    dropped: int = 0
    reader_done: bool = False
    iolog: IO.IoLog | None = field(default=None, repr=False)
    io_note: str = ""  #: why no io log is kept for this lane ("" when one is, or none was asked)
    stopped: bool = False
    cleaned: bool = False
    threads: list = field(default_factory=list, repr=False)

    def redact(self, v):
        if isinstance(v, str):
            for s in self.secrets:
                v = v.replace(s, "[redacted]")
        return v


def _read_stdout(run: _Run) -> None:
    spec, stream = run.spec, run.popen.stdout  # type: ignore[attr-defined]
    cap = DEFAULT.max_line_chars
    mapper = stream_map.Mapper(spec.stream_rules)
    try:
        while True:
            line = stream.readline(cap + 1)
            if not line:
                break
            if run.iolog is not None:
                run.iolog.feed("out", "stdout", line)
            if len(line) > cap and not line.endswith("\n"):
                while (rest := stream.readline(cap + 1)) and not rest.endswith("\n"):
                    pass  # drop the overlong line to its end, never buffer it
                if run.iolog is not None:
                    run.iolog.flush()
                    run.iolog.frame(
                        "meta", "marker", f"a stdout line over {cap} chars: its rest is not kept"
                    )
                mapper.lost()
                with run.cond:
                    run.skipped += 1
                    run.unread += 1
                continue
            evs = mapper.line(line)
            with run.cond:
                if not evs:
                    run.skipped += 1
                    run.unread += 1
                    continue
                run.unread = 0
                for ev in evs:  # a rule may emit several events from one line
                    fields = {k: run.redact(v) for k, v in ev.fields.items()}
                    run.seq += 1
                    run.seen.add(ev.event)
                    if ev.event == "started" and isinstance(fields.get("session"), str):
                        run.session = fields["session"]
                    if len(run.buf) >= max(1, spec.event_buffer):
                        run.buf.popleft()
                        run.dropped += 1
                    run.buf.append(LaneEvent(run.seq, spec.name, ev.event, fields))
                run.cond.notify_all()
    except (OSError, ValueError):
        pass
    finally:
        with run.cond:
            run.reader_done = True
            run.cond.notify_all()


def _read_stderr(run: _Run) -> None:
    try:
        for chunk in iter(lambda: run.popen.stderr.read(1024), ""):  # type: ignore[attr-defined]
            run.stderr.extend(chunk)
            if run.iolog is not None:
                run.iolog.feed("out", "stderr", chunk)
    except (OSError, ValueError):
        pass


def _open_iolog(run: _Run, secret_values: tuple[str, ...]) -> None:
    """Start the lane's io log when its spec asks for one: the start and the prompt are its first
    frames. A log that cannot be kept leaves the lane running and the reason in its status."""
    want = run.spec.io_log
    if isinstance(want, IO.Refused):
        run.io_note = f"io log not kept: {want.reason}"
        return
    if not isinstance(want, IO.Spec):
        return
    got = IO.open_log(replace(want, secrets=(*want.secrets, *secret_values)))
    if isinstance(got, IO.Refused):
        run.io_note = f"io log not kept: {got.reason}"
        return
    run.iolog = got
    prog = Path(run.spec.argv[0]).name if run.spec.argv else "?"
    got.frame(
        "meta",
        "start",
        f"pid {run.popen.pid}; program {prog}; scope {run.spec.scope}; resume {run.spec.resume}",  # type: ignore[attr-defined]
    )
    if run.spec.prompt:
        got.frame("in", "prompt", run.spec.prompt)


def _close_iolog(run: _Run, code: int | None, state: str) -> None:
    """The exit frame (once) and the end of the log; what the readers still held is written first.
    A reader still open (a grandchild holds the pipe) is said in the frame: what it reads after is
    not kept."""
    log = run.iolog
    if log is None or log.closed:
        return
    for t in run.threads:  # the readers drain what is left in the pipes before the exit is written
        t.join(timeout=2)
    late = (
        "; an output reader is still open, later output is not kept"
        if any(t.is_alive() for t in run.threads)
        else ""
    )
    log.finish(f"exit {code} ({state}){late}")


def _io_failure(run: _Run) -> str:
    """Why the io log stopped (a full disk, say), "" while it is fine or none is kept."""
    return run.iolog.failed if run.iolog is not None else ""


def _write_stdin(popen, text: str) -> None:
    with contextlib.suppress(OSError, ValueError):
        popen.stdin.write(text)
        popen.stdin.close()


def _caps(base: frozenset[str], spec: LaunchSpec) -> frozenset[str]:
    """What THIS lane can do: no resume without a resume flag, no usage or tool events
    without a stream rule that emits them."""
    caps = set(base)
    if not spec.resume:
        caps.discard("resume")
    emits = {e for rule in spec.stream_rules for e in rule.emits}
    for cap, ev in (("usage", "usage"), ("tool_events", "tool")):
        if ev not in emits:
            caps.discard(cap)
    return frozenset(caps)


def _identity(cwd: str | None, env: Mapping[str, str]) -> dict[str, str] | Result:
    """The git identity a lane in ``cwd`` commits under, as variables, or a failed Result.

    A private HOME hides the launcher's global git config (B6a483bb0f5), so the launcher reads
    what git resolves for ``cwd`` and hands over those values, never the file. A variable ``env``
    already sets stays. No placeholder: a repository with no identity refuses the launch. A lane
    outside any work tree has nothing to commit, so it needs none."""
    if cwd is None:
        return {}
    tree = G.run(cwd, "rev-parse", "--is-inside-work-tree", timeout=G.PROBE_TIMEOUT)
    if tree.unavailable:
        return failed(f"cannot read the git identity of {cwd}: {tree.err}")
    if tree.out != "true":
        return {}
    found: dict[str, str] = {}
    absent: list[str] = []
    for key, names in IDENTITY_ENV:
        need = [n for n in names if not env.get(n)]
        if not need:
            continue
        r = G.run(cwd, "config", "--get", key, timeout=G.PROBE_TIMEOUT)
        if r.unavailable:
            return failed(f"cannot read the git identity of {cwd}: {r.err}")
        if r.out:
            found.update(dict.fromkeys(need, r.out))
        else:
            absent.append(key)
    if absent:
        return failed(
            f"{cwd} has no git {' or '.join(absent)}, so a lane could not commit there: "
            f"set it with `git config`, or give the lane GIT_AUTHOR_* and GIT_COMMITTER_*"
        )
    return found


def _prepare(spec: LaunchSpec, private: list[Path]):
    """(rendered argv, child env, placeholder values) or a failed Result. Directories made
    here are appended to ``private`` so the caller can remove them on failure."""
    try:
        home = spec.home
        if home is None:
            home = fsio.unused_dir("ddflow-lane-")
            home.mkdir(mode=0o700)  # fails if the name was taken meanwhile
            private.append(home)
        else:
            home.mkdir(parents=True, exist_ok=True)
        home.chmod(0o700)
        values = dict(spec.values)
        if spec.prompt and "{prompt_file}" in spec.argv:
            pf = home / "prompt.txt"
            fsio.atomic_write(pf, spec.prompt, mode=0o600)
            private.append(pf)
            values["prompt_file"] = str(pf)
        r = render_argv.render(spec.argv, values, env=dict(spec.env), environ=os.environ)
    except (EngineError, OSError) as e:
        return failed(f"cannot prepare the launch: {e}")
    if r.missing:
        return failed(f"key environment variable(s) not set: {', '.join(r.missing)}")
    env = _given_env(spec, r.env, {n: os.environ[n] for n in spec.pass_env if n in os.environ})
    identity = _identity(spec.cwd, env)
    if isinstance(identity, Result):
        return identity
    env.update(identity)
    _name_operator_home(env)
    try:  # host-wide locks stay the host's (`hoststate`)
        env[HOST_STATE_ENV] = str(state_home())
    except RuntimeError as e:  # a lane would lock under its private HOME, seen by nobody
        return failed(f"cannot start a lane: {e}")
    _private_home(env, spec, home)
    return r, env, values


def _given_env(
    spec: LaunchSpec, rendered: Mapping[str, str], inherited: Mapping[str, str]
) -> dict[str, str]:
    """What a lane is given on top of what it ``inherited`` (``pass_env``): its fixed variables,
    the key variables ``rendered`` from their source names and its secrets, later ones winning."""
    env = dict(inherited)
    env.update(spec.fixed_env)
    env.update(rendered)
    env.update(spec.secret_env)
    return env


def _name_operator_home(env: dict[str, str]) -> None:
    """The lane's HOME is private, so the operator's is named apart: what a `~` means in a transcript
    root and in a reviewer's key file."""
    if operator := operator_home():
        env[OPERATOR_HOME_ENV] = operator


def _private_home(env: dict[str, str], spec: LaunchSpec, home: Path) -> None:
    """Point ``env`` at the lane's private home. Called last: nothing in the spec may point the
    lane back at the real home."""
    env["HOME"] = str(home)
    if spec.home_env:
        env[spec.home_env] = str(home)


def preview_env(spec: LaunchSpec, environ: Mapping[str, str]) -> dict[str, str]:
    """The environment a lane started from ``spec`` by a launcher whose environment is
    ``environ`` would hand its children, without starting it and without writing a file: what a
    check made BEFORE the launch must judge (a tool's route, a key variable, a key file). The same
    steps as the start itself; left out are the git identity and the host-state directory, which
    no gate route reads. It holds the lane's secrets, so it is passed to a child process and never
    printed or stored."""
    keys = {child: environ[src] for child, src in spec.env.items() if src in environ}
    env = _given_env(spec, keys, {n: environ[n] for n in spec.pass_env if n in environ})
    _name_operator_home(env)
    if spec.home is not None:
        _private_home(env, spec, spec.home)
    return env


class ProcessHeadless:
    """``Lane`` for a child process. One instance serves any number of lanes."""

    capabilities = frozenset({"interrupt", "resume", "usage", "tool_events"})

    def start(self, spec: LaunchSpec) -> _Run | Result:
        if spec.scope not in ("none", "systemd"):
            return failed(f"unknown scope {spec.scope!r}: none or systemd")
        if spec.scope == "systemd" and not (shutil.which("systemd-run") and systemd_available()):
            return unavailable(
                "scope=systemd needs systemd-run (254 or newer, for --expand-environment=no) "
                "and a user manager; not falling back"
            )
        private: list[Path] = []
        prep = _prepare(spec, private)
        if isinstance(prep, Result):
            self._rm(private)
            return prep
        r, env, _ = prep
        run_id = f"{spec.name}-{secrets.token_hex(3)}"
        argv, unit = list(r.argv), ""
        if spec.scope == "systemd":
            unit = f"ddflow-lane-{run_id}"
            argv = [
                "systemd-run",
                "--user",
                "--scope",
                "--quiet",
                "--collect",
                NO_EXPAND,
                f"--unit={unit}",
                "--",
                *argv,
            ]
        try:
            p = proc.spawn_stdio(argv, cwd=spec.cwd, env=env, text=True)
        except (OSError, ValueError) as e:
            self._rm(private)
            return failed(f"cannot start {argv[0]}: {e}")
        secret_values = tuple(
            v for v in (*r.env.values(), *spec.secret_env.values()) if len(v) >= SECRET_MIN
        )
        run = _Run(
            run_id,
            spec,
            p,
            _caps(self.capabilities, spec),
            secrets=secret_values,
            private=private,
            unit=unit,
        )
        _open_iolog(run, secret_values)
        for fn in (_read_stdout, _read_stderr):
            t = threading.Thread(target=fn, args=(run,), daemon=True)
            t.start()
            run.threads.append(t)
        if spec.prompt and "{prompt_file}" not in spec.argv:
            threading.Thread(target=_write_stdin, args=(p, spec.prompt), daemon=True).start()
        else:
            with contextlib.suppress(OSError):
                p.stdin.close()
        return run

    def events(self, h: _Run, idle_s: float | None = None) -> Iterator[LaneEvent]:
        while True:
            with h.cond:
                if not h.buf and not h.reader_done:
                    h.cond.wait(timeout=idle_s)
                if h.buf:
                    ev = h.buf.popleft()
                elif h.reader_done or idle_s is not None:
                    return
                else:
                    continue
            yield ev

    def steer(self, h: _Run, text: str) -> Result:
        return unavailable(
            "process-headless cannot steer a running process: the prompt is its argv"
        )

    def interrupt(self, h: _Run) -> Result:
        if h.popen.poll() is not None:
            return failed("the lane has ended")
        proc.kill_group(h.popen, 2)  # SIGINT to the group
        return ok("SIGINT sent to the process group")

    def stop(self, h: _Run, grace_s: float | None = None) -> Result:
        p = h.popen
        grace = h.spec.stop_grace_s if grace_s is None else grace_s
        h.stopped = h.stopped or p.poll() is None
        if p.poll() is None:
            proc.kill_group(p, 15)
            try:
                p.wait(timeout=max(0.0, grace))
            except proc.TimeoutExpired:  # asking was not enough
                pass
        # the group may outlive its leader: always finish with a group kill, then reap
        proc.kill_group(p)
        proc.stop_group(p, reap_s=proc.TIMEOUTS["drain"])
        if h.unit:
            proc.capture(
                ["systemctl", "--user", "stop", f"{h.unit}.scope"], timeout=proc.TIMEOUTS["instant"]
            )
        for t in h.threads:
            t.join(timeout=2)
        _close_iolog(h, p.returncode, "stopped")
        self._cleanup(h)
        return ok(f"exit {p.returncode}")

    def status(self, h: _Run) -> LaneStatus:
        code = h.popen.poll()
        if code is not None:
            for t in h.threads:
                t.join(timeout=2)  # the stream is at its end once the child is
        with h.cond:
            state = (
                "running"
                if code is None
                else ("stopped" if h.stopped else "exited" if code == 0 else "failed")
            )
            if code is not None:
                _close_iolog(h, code, state)
            no_result = state == "exited" and "settled" not in h.seen
            hit = None
            if code is not None and h.spec.limit is not None:
                hit = limit_detect.detect(
                    h.spec.limit, exit_code=code, events=h.seen, text="".join(h.stderr)
                )
            return LaneStatus(
                state=state,
                pid=h.popen.pid,
                exit_code=code,
                exit_meaning=h.spec.exit_codes.get(str(code), "") if code is not None else "",
                limit=hit.by if hit else "",
                reset=hit.reset if hit else "",
                session=h.session,
                events=h.seq,
                skipped=h.skipped,
                dropped=h.dropped,
                capabilities=h.capabilities,
                detail=NO_RESULT_DETAIL if no_result else (h.io_note or _io_failure(h)),
            )

    @staticmethod
    def _rm(paths: list[Path]) -> None:
        for d in paths:
            if d.is_dir():
                fsio.rmtree_owned(d)
            else:
                d.unlink(missing_ok=True)

    def _cleanup(self, h: _Run) -> None:
        if not h.cleaned:
            h.cleaned = True
            try:
                if h.iolog is not None:
                    h.iolog.close()
            finally:
                self._rm(h.private)


_: Lane = ProcessHeadless()  # the class satisfies the contract (checked at import)
register_transport(TRANSPORT, ProcessHeadless)
