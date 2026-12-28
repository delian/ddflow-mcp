"""Start a lane's pty supervisor detached, in a systemd unit of its own (RS-pty-supervisor).

The supervisor is the lane's parent, so it must not die with the control agent that asked for it:
it is launched as ``systemd-run --user --scope --unit ddflow-job-<lane>-<token>`` (the cgroup of its
own, `services/lanes/unit.py`: the same plan and the same `[lanes] job_unit` knob as detached jobs),
double-forks, and the launcher only waits (bounded by ``[pty_sup] start_timeout_s``) for the state
file to say ``running``. Where systemd cannot run a scope, ``auto`` falls back to a plain session of
its own and says so; ``required`` refuses. What it does NOT survive: a reboot and a user-manager stop
(docs/ddflow/lane-pty.md; the maintenance protocol and boot-id resume cover those).
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ...adapters import fsio
from ...adapters import proc as P
from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.env import DEFAULT as ENV
from ...adapters.env import PATH_SEP
from ...config import Config
from .. import workdir as WD
from ..lanes import unit as UNIT
from . import client as CL
from . import spec as SP
from . import wiring

_LOCK_SLACK_S = (
    1.0  #: how long past `start_timeout_s` a second start waits for the lane's start lock
)
_POLL_S = 0.05  #: how often a launcher looks at the state file while it waits for the supervisor
_LOG_SHOWN = 600  #: bytes of the supervisor's own log quoted in a failed start


@dataclass
class Started:
    ok: bool
    reason: str = ""
    work: Path | None = None
    state: dict[str, Any] = field(default_factory=dict)
    unit: dict[str, str] = field(default_factory=dict)


def work_dir(repo: Path, cfg: Config, lane: str) -> tuple[Path | None, str]:
    """The lane's durable work directory, or why not (a bad name, outside the repo, over its cap)."""
    got = WD.ensure(repo, cfg, lane)
    if (
        not got.ok and "cannot create" in got.reason
    ):  # another start made it first (`ensure` races on its mkdir)
        got = WD.ensure(repo, cfg, lane)
    return (got.path, "") if got.ok and got.path is not None else (None, got.reason)


def settings_dict(cfg: Config) -> dict[str, Any]:
    """`[pty_sup]` as the launcher has it, for the spec: the supervisor runs with these values."""
    return asdict(cfg.pty_sup)


def running(work: Path) -> dict[str, Any] | None:
    """The state of the lane's supervisor when it is alive and its lane has not ended, else None."""
    st = SP.read_state(work)
    return st if st and st.get("status") == "running" and SP.supervisor_alive(st) else None


def start(  # noqa: PLR0913 - the launch's own named options, all keyword-only
    repo: Path,
    cfg: Config,
    lane: str,
    argv: Sequence[str],
    *,
    item: str = "",
    cwd: str = "",
    env_names: Sequence[str] = (),
    secret_names: Sequence[str] = (),
    fixed_env: Mapping[str, str] | None = None,
    owner: str = "",
    epoch: int = 0,
) -> Started:
    """Launch the supervisor of ``lane`` running ``argv`` (a list, never a shell line)."""
    if not cfg.pty_sup.enabled:
        return Started(False, "[pty_sup] enabled is false: no pty supervisor is started")
    if why := wiring.pty().unsupported() or wiring.endpoint().unsupported():
        return Started(False, why)
    if not argv or not all(isinstance(a, str) for a in argv):
        return Started(False, "a lane command is a non-empty list of strings")
    work, why = work_dir(Path(repo), cfg, lane)
    if work is None:
        return Started(False, why)
    folder = SP.ensure_folder(work)
    if isinstance(folder, str):
        return Started(False, folder, work=work)
    try:  # one start at a time per lane: the check, the cleanup and the launch are one step
        with fsio.file_lock(folder / SP.LOCK, float(cfg.pty_sup.start_timeout_s) + _LOCK_SLACK_S):
            spec = SP.Spec(
                lane=lane, repo=str(Path(repo).resolve()), argv=list(argv), item=item, cwd=cwd,
                env_names=list(env_names), secret_names=list(secret_names), fixed_env=dict(fixed_env or {}),
                owner=owner, epoch=int(epoch), settings=settings_dict(cfg),
            )  # fmt: skip
            return _launch(cfg, work, folder, spec)
    except fsio.LockTimeout:
        return Started(False, f"another start of lane {lane} did not finish in time", work=work)


def _launch(cfg: Config, work: Path, folder: Path, spec: SP.Spec) -> Started:
    """The start itself, under the lane's start lock."""
    if running(work) is not None:
        return Started(False, f"lane {spec.lane} already has a running pty supervisor", work=work)
    # The socket stays: a live supervisor whose state is gone would miss it and end its lane. The
    # listener of the new one replaces a dead one's.
    (folder / SP.STATE).unlink(missing_ok=True)
    path = SP.write_spec(work, spec)
    plan = UNIT.plan(cfg, owner=spec.owner or spec.lane, item=spec.lane)
    if plan.refusal:
        return Started(False, plan.refusal, work=work)
    cmd = [
        *plan.argv,
        sys.executable,
        "-P",
        "-m",
        "ddflow.services.ptysup",
        str(path),
        "--daemonize",
    ]
    unit = plan.evidence()
    if plan.fallback:
        unit["fallback"] = plan.fallback
    return _wait(cfg, work, _spawn(cmd, folder), unit)


def _env() -> dict[str, str]:
    """The launcher's environment with this very ddflow first on PYTHONPATH: the supervisor runs the
    code that started it, wherever that was imported from (an installed copy, a checkout)."""
    root = str(Path(__file__).resolve().parents[3])
    env = dict(ENV.snapshot())
    env["PYTHONPATH"] = PATH_SEP.join(p for p in (root, env.get("PYTHONPATH", "")) if p)
    return env


def _spawn(cmd: list[str], folder: Path) -> Any:
    """Start the launcher command with its output on the supervisor log (0600, appended)."""
    fd = fsio.open_append_nofollow(folder / SP.LOG, 0o600)
    try:
        return P.popen(
            cmd, stdout=fd, stderr=fd, start_new_session=True, close_fds=True, env=_env()
        )
    finally:
        fsio.close_fd(fd)


def _wait(cfg: Config, work: Path, proc: Any, unit: dict[str, str]) -> Started:
    """Wait for the supervisor to report running (or failed) within ``start_timeout_s``."""
    end = CLOCK.monotonic() + float(cfg.pty_sup.start_timeout_s)
    while CLOCK.monotonic() < end:
        st = SP.read_state(work) or {}
        up = (
            st.get("status") == "running"
            and SP.socket_path(work).exists()
            and SP.supervisor_alive(st)
        )
        if up or st.get("status") == "exited":  # a lane that ended at once did start
            proc.poll()  # reap the launcher (the supervisor forked away from it)
            return Started(True, work=work, state=st, unit=unit)
        if st.get("status") == "failed":
            return Started(
                False,
                f"the supervisor failed to start: {st.get('reason', '?')}",
                work=work,
                state=st,
                unit=unit,
            )
        if proc.poll() not in (None, 0) and not st:
            return Started(
                False,
                f"the supervisor process ended with {proc.returncode}{_log_tail(work)}",
                work=work,
                unit=unit,
            )
        CLOCK.sleep(_POLL_S)
    return Started(
        False,
        f"the supervisor did not report running in {cfg.pty_sup.start_timeout_s:g}s{_log_tail(work)}",
        work=work,
        unit=unit,
    )


def _log_tail(work: Path) -> str:
    try:
        data, _ = fsio.read_tail_nofollow(SP.folder(work) / SP.LOG, _LOG_SHOWN)
    except OSError:
        return ""
    text = data.decode("utf-8", "replace").strip()
    return f": {text}" if text else ""


def probe(work: Path, timeout: float) -> CL.Reply:
    """Ask the live supervisor of ``work`` for its status (see `client.status`)."""
    return CL.status(SP.socket_path(work), timeout)
