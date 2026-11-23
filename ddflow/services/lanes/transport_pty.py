"""The ``pty`` lane transport: a lane whose process a pty supervisor owns (RS-pty-supervisor).

One backend of the `Transport` port (``ddflow.adapters.transport``), registered as ``pty``. The
verbs map onto the supervisor (`services/ptysup`): **start** launches it detached in its own unit,
**signal** sends the signal to the lane's process group over its socket, **observe** asks it (or its
state file when it is gone), **copy_in** and **copy_out** move files in the lane's durable work
directory (``lane.log`` is the plain text of the lane's output, read from its io log), **cleanup**
stops the supervisor and removes its ``pty/`` folder. The io log and anything else in the work
directory stay: that is the durable record, not a scratch directory.

Rules of the port: a lane name is one plain file name; a lane that cannot be reached is ``failed``
or ``unavailable`` with the reason, never ``ok``; a file read back is cut at its cap with nothing
left at the destination on failure.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

from ...adapters import fs
from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.lanes import LaneStatus, Result, failed, ok, unavailable
from ...config import Config
from .. import lane_iolog as IO
from .. import lane_iolog_view as IV
from .. import workdir as WD
from ..ptysup import client as CL
from ..ptysup import ident as ID
from ..ptysup import launch as LA
from ..ptysup import spec as SP

#: The lane's plain-text output, built from its io log on `copy_out`.
LOG = "lane.log"
#: Terminal control sequences removed from the text: colours, cursor moves, titles, bare carriage returns.
_ANSI = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Z0-9]|\r"
)
_CHUNK = 65_536  #: bytes per read of a file being copied out


class PtyTransport:
    """`Transport` for a lane held by a pty supervisor. One instance serves any number of lanes."""

    name = "pty"

    def __init__(
        self,
        repo: Path | str | None = None,
        cfg: Config | None = None,
        *,
        owner: str = "",
        epoch: int = 0,
        item: str = "",
        timeout_s: float | None = None,
    ) -> None:
        self.target = "local"
        self.repo = Path(repo) if repo is not None else Path.cwd()
        self.cfg = cfg if cfg is not None else Config.load(self.repo)
        self.owner, self.epoch, self.item = owner, int(epoch), item
        self.timeout_s = (
            float(self.cfg.pty_sup.call_timeout_s) if timeout_s is None else float(timeout_s)
        )

    def _work(self, lane: str) -> tuple[Path | None, str]:
        return LA.work_dir(self.repo, self.cfg, lane)

    def _hello(self, lane: str, mode: str) -> CL.Hello | str:
        if self.owner or self.epoch:
            return CL.Hello(mode=mode, owner=self.owner, epoch=self.epoch, name="transport")
        return ID.hello_for(self.repo, self.cfg, lane, name="transport", mode=mode)

    def start(self, lane: str, argv: Sequence[str]) -> Result:
        got = LA.start(
            self.repo, self.cfg, lane, argv, item=self.item, owner=self.owner, epoch=self.epoch
        )
        if got.ok:
            return ok(
                f"supervisor pid {got.state.get('supervisor_pid')}; unit {got.unit.get('unit', '?')}"
            )
        return unavailable(got.reason) if "enabled is false" in got.reason else failed(got.reason)

    def signal(self, lane: str, sig: str = "TERM") -> Result:
        work, why = self._work(lane)
        if work is None:
            return failed(why)
        hello = self._hello(lane, "ctl")
        if isinstance(hello, str):
            return failed(hello)
        name = (
            "STOP" if sig == "TERM" else sig
        )  # TERM is the graceful stop: SIGTERM, then SIGKILL after the grace
        got = CL.signal_lane(SP.socket_path(work), hello, name, self.timeout_s)
        return ok(f"{sig} sent to the process group") if got.ok else failed(got.reason)

    def observe(self, lane: str) -> LaneStatus | Result:
        work, why = self._work(lane)
        if work is None:
            return failed(why)
        live = CL.status(SP.socket_path(work), self.timeout_s)
        if live.ok:
            return _status(live.status)
        state = SP.read_state(work)
        if state is None:
            return failed(f"no such lane {lane!r}")
        if state.get("status") == "exited":
            return _status(state)
        if state.get("status") == "failed":
            return LaneStatus(
                "failed", detail=str(state.get("reason") or "the supervisor failed to start")
            )
        return LaneStatus(
            "failed",
            pid=state.get("child_pid"),
            detail=f"the supervisor is gone before the lane ended ({live.reason})",
        )

    def copy_in(self, lane: str, local: Path, name: str) -> Result:
        src = Path(local)
        if not src.is_file():
            return failed(f"{src} is not a file to copy in")
        work, why = self._work(lane)
        if work is None:
            return failed(why)
        if not WD._NAME.fullmatch(name):
            return failed(f"{name!r} is not one plain file name")
        try:
            fs.DEFAULT.copy_file(src, work / name)
        except OSError as exc:
            return failed(f"cannot copy {src} into lane {lane!r}: {exc}")
        return ok()

    def copy_out(self, lane: str, name: str, local: Path, max_bytes: int) -> Result:
        work, why = self._work(lane)
        if work is None:
            return failed(why)
        if name == LOG:
            data = self._plain_log(work, max_bytes)
        else:
            src = work / name
            if not WD._NAME.fullmatch(name) or src.is_symlink() or not src.is_file():
                return failed(f"no {name!r} in lane {lane!r}")
            data = _read_capped(src, max_bytes)
            if isinstance(data, str):
                return failed(data)
        try:
            Path(local).write_bytes(data)
        except OSError as exc:
            return failed(f"cannot write {name!r} to {local}: {exc}")
        return ok()

    def _plain_log(self, work: Path, max_bytes: int) -> bytes:
        """The newest ``max_bytes`` of the lane's output as plain text (the cut is at the start)."""
        got = IV.read(
            work, tail=10**9, kinds=("out",), read_bytes=int(self.cfg.lane_io.read_max_bytes)
        )
        text = "\n".join(
            _ANSI.sub("", str(f.get("data", ""))) for f in got.frames if f.get("kind") == "pty"
        )
        raw = (text + "\n").encode("utf-8", "replace") if text else b""
        return raw[-max_bytes:] if max_bytes > 0 else b""

    def cleanup(self, lane: str) -> Result:
        work, why = self._work(lane)
        if work is None:
            return failed(why)
        state = SP.read_state(work)
        if state is not None and SP.supervisor_alive(state):
            hello = self._hello(lane, "ctl")
            if isinstance(hello, str):
                return failed(hello)
            CL.signal_lane(SP.socket_path(work), hello, "STOP", self.timeout_s)
            _wait_gone(state, float(self.cfg.pty_sup.stop_grace_s) + self.timeout_s)
            if SP.supervisor_alive(SP.read_state(work)):
                return failed(f"the supervisor of lane {lane!r} did not end; its folder is kept")
        fs.DEFAULT.rmtree(SP.folder(work))
        return ok(f"removed {SP.folder(work)}; the io log {IO.FILE} is kept")


def _status(st: dict) -> LaneStatus:
    """A supervisor's status or state dict as a `LaneStatus`."""
    pid = st.get("child_pid")
    state = str(st.get("state") or st.get("status") or "")
    if state != "exited":
        return LaneStatus("running", pid=pid)
    code, sig = st.get("exit_code"), int(st.get("signal") or 0)
    if code == 0:
        return LaneStatus("exited", pid=pid, exit_code=0)
    if code is None and sig in (2, 9, 15):
        return LaneStatus("stopped", pid=pid, detail=f"ended by signal {sig}")
    return LaneStatus(
        "failed", pid=pid, exit_code=code, detail=f"ended by signal {sig}" if code is None else ""
    )


def _read_capped(src: Path, max_bytes: int) -> bytes | str:
    data = bytearray()
    try:
        with src.open("rb") as fh:
            while chunk := fh.read(_CHUNK):
                if len(data) + len(chunk) > max_bytes:
                    return f"the file is over the {max_bytes} byte cap"
                data += chunk
    except OSError as exc:
        return f"cannot read {src.name!r}: {exc}"
    return bytes(data)


def _wait_gone(state: dict, limit_s: float) -> None:
    end = CLOCK.monotonic() + limit_s
    while CLOCK.monotonic() < end and SP.supervisor_alive(state):
        CLOCK.sleep(0.05)
