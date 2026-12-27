"""The hard restart (SU-hard-restart): the shim replaces itself with its new code, same stdio.

A worker swap never replaces the shim, so a change of the shim's own code used to need a
reconnect by hand. With `[mcp].shim_hard_restart` on, the shim execs its own launch command
again: same pid, same descriptors, so the client keeps its connection and sees a slower next call.

    1. wanted: the shim's code changed on disk, and (`on_upgrade`) `ddflow upgrade` asked for that
       code (`stale.asked`) or (`auto`) nobody needs to;
    2. tried: the same launch, environment and state run as a separate process, which must answer
       `CHECK` with the state it took over and the stamp of the code it runs. The old shim keeps
       serving meanwhile;
    3. idle: no call pending, no old worker, no swap, no announcement open, no input read but not
       handled. Until then the restart waits and calls go on;
    4. replaced: the idle worker is drained, everything of 2 and 3 is looked at again, then exec.

Neither 2 nor 4 happens before the shim's files were left alone for `stale.SETTLE_NS`: a merge
writes many of them in a row. What is left is a change in the moment the new process needs to
import them (about a tenth of a second): it cannot be checked by anyone but itself.

Any doubt keeps the old shim serving, and `refused` says why with "restart your agent". Tries per
version of the code and restarts per window are bounded by the worker's restart limits.

What the client negotiated crosses the exec in one environment variable, removed at once by the
new process; it holds names, versions and ids, never message text. Input the client sent
meanwhile stays in the pipe (`wire.LineInput`). Windows cannot replace a process in place (its
exec starts another one and ends this one, which the client sees as an exit): refused there.

Ports and adapters: the shim is stdlib-only and may import nothing of ddflow but this package, so
its operating-system calls have their homes inside it. This module has none: `shim` hands it
the exec, the environment and the clock (`Host`), `child` starts and ends the check's process,
`wire` reads the client's descriptor and frames JSON-RPC.
"""

from __future__ import annotations

import json
import re
import sys
import threading
from collections import deque
from collections.abc import Callable, Mapping, MutableMapping
from typing import TYPE_CHECKING, Any, NamedTuple

from . import announce as AN
from . import retire as RT
from . import stale as ST
from .child import Check
from .limits import DEFAULTS, RESTART_AUTO, RESTART_OFF, RESTART_ON_UPGRADE, clamp
from .wire import LineInput, answer, in_place, log, request

if TYPE_CHECKING:
    from .child import Worker
    from .shim import Shim

STATE_ENV = "DDFLOW_MCP_SHIM_STATE"
#: The form of the handed-over state: another form is not adopted (and so fails the try).
FORM = 1
#: The request a new shim on trial answers with the state it took over.
CHECK = "ddflow/shim/restart-check"
OFF, ON_UPGRADE, AUTO = RESTART_OFF, RESTART_ON_UPGRADE, RESTART_AUTO
#: One environment string must stay far below the kernel's 128 KiB.
MAX_STATE_BYTES = 65536
#: How often a wanted restart looks again whether the shim is idle.
TICK_S = 0.25
#: What a step of the restart may raise: no thread or process to be had, a file or pipe gone, a
#: state of another shape. `Restart.idle` turns each into a refusal.
_GOES_WRONG = (OSError, RuntimeError, ValueError, LookupError, TypeError, AttributeError)
_ERROR = re.compile(r"^([A-Za-z_.]*(?:Error|Exception|Interrupt|Exit))\b")


class Host(NamedTuple):
    """What a restart needs of the operating system, from `shim`, the home of it."""

    replace: Callable[[str, list[str], dict[str, str]], None]  # `os.execve`
    env: Mapping[str, str]
    clock: Callable[[], float]  # monotonic, and the same one after an exec


class Restart:
    """One shim's restart: what is wanted, what was tried, and why it is not done."""

    def __init__(self, shim: Shim, host: Host):
        self.shim, self.host = shim, host
        self.launch = [sys.executable, *getattr(sys, "orig_argv", [""])[1:]]
        self.input: LineInput | None = None
        self.wanted = False
        self.trying: threading.Thread | None = None
        self.candidate: Check | None = None  # a new shim on its check
        self.closed = False  # the client is gone: no check may outlive this process
        self.proved = ""  # the stamp of the code a try succeeded on
        self.tries: dict[str, int] = {}  # stamp -> tries
        self.done: deque[float] = deque()  # when this connection restarted (across the execs)
        self.refused = ""
        self.trial = False
        #: The digest of the interface the client was last told of; None: it had no worker yet;
        #: "": its lists came from a snapshot that does not name its interface (`served`).
        self.told: str | None = None

    # -- asking -------------------------------------------------------------------------------

    def waits(self) -> bool:
        """Whether it restarts when `ddflow upgrade` asks, and it can be done at all (else
        `refused` has said why since the start)."""
        return self.shim.lim["hard_restart"] == ON_UPGRADE and self.input is not None

    def look(self) -> None:
        """At a look that finds the worker current: `ddflow upgrade` may ask at any time after the
        shim's own code was found changed."""
        if self.shim.own_said and self.waits():
            ST.note_own(self.shim)

    def willing(self, now: str) -> bool:
        """Whether the code `now` on disk is reason enough to restart: with `auto` any is."""
        if self.waits():
            return ST.asked(self.shim.repo, now)
        return self.shim.lim["hard_restart"] == AUTO and self.input is not None

    def noticed(self, now: str) -> None:
        """The code `now` is on disk and wanted. One that failed for good was refused already."""
        if self.tries.get(now, 0) < self.shim.lim["restart_max"]:
            self.request()

    def request(self) -> None:
        """Restart as soon as it is safe (any thread)."""
        if self.input is None:
            return self.refuse(self.refused or "hard restart is off ([mcp].shim_hard_restart)")
        self.wanted = True
        self.input.wake()

    def refuse(self, why: str) -> None:
        self.wanted, self.refused = False, why
        log(f"hard restart: not done, {why}: the old shim keeps serving, restart your agent")
        ST.record_worker(self.shim, self.shim.worker)

    # -- the main loop's part -----------------------------------------------------------------

    def idle(self) -> float | None:
        """Called with no input in hand. Does not return when the shim was replaced. Nothing that
        goes wrong here may reach the reader: that would end the client's connection."""
        if not self.wanted:
            return None
        try:
            return self._advance()
        except _GOES_WRONG as exc:
            self.refuse(f"it failed ({type(exc).__name__})")
            return None

    def _advance(self) -> float | None:
        now = ST.stamp(ST.own_scan(self.shim.src_root))
        if now == ST.stamp(self.shim.own):
            self.wanted = False  # the code on disk is the code that runs
            return None
        if self.shim.lim["hard_restart"] == OFF:  # a worker started meanwhile told so
            self.refuse("[mcp].shim_hard_restart was turned off")
            return None
        if self.waits() and not self.willing(now):
            self.wanted = False  # other code than `ddflow upgrade` asked for came meanwhile
            return None
        if not ST.own_settled(self.shim.src_root):
            return TICK_S  # somebody is writing it
        if self.trying is not None:
            if self.trying.is_alive():
                return TICK_S
            self.trying = None
        if self.proved != now:
            return self.start_try(now)
        if self.busy():
            return TICK_S
        self.replace(now)
        return TICK_S if self.wanted else None

    def start_try(self, now: str) -> float | None:
        most, window = self.shim.lim["restart_max"], self.shim.lim["restart_window_s"]
        while self.done and not 0 <= self.host.clock() - self.done[0] <= window:
            self.done.popleft()
        if len(self.done) >= most:
            self.refuse("it restarted too often just now")
            return None
        if self.tries.get(now, 0) >= most:
            self.refuse(self.refused or "the new shim failed its check")
            return None
        self.tries[now] = self.tries.get(now, 0) + 1  # before it runs: however it ends, it counts
        trying = threading.Thread(
            target=self.try_new, args=(now,), name="ddflow-shim-try", daemon=True
        )
        trying.start()  # may fail: `close` can only wait for one that started
        self.trying = trying
        return TICK_S

    def busy(self) -> str:
        """What a restart would lose now, or ""."""
        s, a = self.shim, AN.of(self.shim)
        with s.lock:
            if s.pending or s._awaiting_client_replies:
                return "a call is running"
            if s.retiring:
                return "an old worker is not gone"
            if vars(s).get("swapping"):
                return "a worker swap is running"
            if vars(s).get("untold_swaps"):
                return "a worker swap is not announced yet"
        if a.quiet or a.cap or a.wait:
            return "an announcement is open"
        return ""

    # -- the try ------------------------------------------------------------------------------

    def try_new(self, now: str) -> None:
        """Run the new shim beside this one; `proved` when it took the state over."""
        try:
            why = self._try(now)
        except (OSError, ValueError) as exc:
            why = f"the new shim could not be checked ({type(exc).__name__})"
        if why:
            self.refused = why
            log(f"hard restart: {why}")
        else:
            self.proved, self.refused = now, ""
        if self.input is not None:
            self.input.wake()

    def _try(self, now: str) -> str:
        state = self.state()
        text = dumps({**state, "trial": True})
        if len(text) > MAX_STATE_BYTES:
            return "the connection's state is too large to hand over"
        try:
            check = self._start_check({**self.host.env, STATE_ENV: text})
            ask = json.dumps(request(1, CHECK)) + "\n"
            ended = check.ask(ask, self.shim.lim["hello_timeout_s"])
        finally:
            self.candidate = None
        if ended is None:
            return "the new shim did not answer its check in time"
        code, out, err = ended
        if code != 0:
            found = [m[1] for ln in err.splitlines() if (m := _ERROR.match(ln))]
            return f"the new shim stopped with {found[-1] if found else code}"
        try:
            (line,) = out.splitlines()
            said = json.loads(line)["result"]
        except (ValueError, KeyError, TypeError):
            return "the new shim did not answer its check"
        if not (isinstance(said, dict) and {"root", "own", "state"} <= said.keys()):
            return "the new shim did not answer its check"
        want = {"root": str(self.shim.src_root), "own": now, "state": json.loads(dumps(state))}
        for key, why in (
            ("root", "the new shim would run another copy of ddflow"),
            ("own", "the new shim runs other code than is on disk"),
            ("state", "the new shim did not take over the connection's state"),
        ):
            if said[key] != want[key]:
                return why
        return ""

    def _start_check(self, env: dict[str, str]) -> Check:
        check = Check(self.launch, env)
        with self.shim.lock:
            self.candidate, late = check, self.closed
        if late:
            check.end()
        return check

    def close(self) -> None:
        """The client is gone: end a check that runs, and wait until its process is collected."""
        with self.shim.lock:
            self.closed, check = True, self.candidate
        if check is not None:
            check.end()
        if self.trying is not None:
            self.trying.join(5)

    # -- the replacement ----------------------------------------------------------------------

    def replace(self, now: str) -> None:
        """Drain the idle worker, look again, exec. Returns only when it was not done: the shim
        then carries on, and the next call starts a worker."""
        s = self.shim
        with s.spawn_lock:  # no worker starts or is swapped from here
            state = self.state()
            with s.lock:
                old, s.worker = s.worker, None
                if old is not None:
                    s.retiring.append(old)
            if old is not None:
                RT.retire(s, old)
            state["done"] = [*state["done"], self.host.clock()]
            with AN.of(s).lock, s.out_lock, s.lock:  # nobody is writing, nobody will
                if s.gone or self.busy():
                    return  # (a late notification opened one: look again later)
                if s.lim["hard_restart"] == OFF:
                    return  # turned off since it was decided: `_advance` says so
                if ST.stamp(ST.own_scan(s.src_root)) != now:
                    return  # changed again since the try: try that
                if not ST.own_settled(s.src_root):
                    return  # somebody began to write: wait for the end of it
                log("hard restart: the shim is replaced by its new code")
                try:
                    s.out.flush()
                    env = {**self.host.env, STATE_ENV: dumps(state)}
                    self.host.replace(self.launch[0], self.launch, env)
                except (OSError, ValueError) as exc:
                    why = f"the process could not be replaced ({type(exc).__name__})"
        self.tries[now] = self.shim.lim["restart_max"]  # it would only fail again
        self.refuse(why)

    # -- the state ----------------------------------------------------------------------------

    def state(self) -> dict[str, Any]:
        """What the client negotiated and was told: all that must outlive this process."""
        s, a = self.shim, AN.of(self.shim)
        snap = s.snapshot  # read once: a swap in another thread may drop it
        with a.lock, s.lock:
            return {
                "form": FORM,
                "protocol": s.protocol,
                "client_info": dict(s.client_info),
                "connection": s.connection,
                "digest": "" if snap and "interface" not in snap else self.told,
                "done": list(self.done),
                "announce": {
                    "modern": a.modern,
                    "info": dict(a.info),
                    "session": a.session,
                    "watching": a.watching,
                    "unacknowledged": a.unacknowledged,
                    "subs": [[cid, dict(on)] for cid, on in a.subs.items()],
                    # (left out when not known, as by a shim older than this field)
                    **({} if a.offered is None else {"offered": a.offered}),
                },
            }

    def adopt(self, data: dict[str, Any]) -> None:
        """Take over the connection another process handed on. ValueError when it cannot."""
        ann = data.get("announce")
        subs = ann.get("subs") if isinstance(ann, dict) else None
        ok = (
            data.get("form") == FORM
            and all(isinstance(data.get(k), str) for k in ("protocol", "connection"))
            and ("digest" in data and isinstance(data["digest"], (str, type(None))))
            and isinstance(data.get("client_info"), dict)
            and isinstance(data.get("done"), list)
            and isinstance(ann, dict)
            and isinstance(ann.get("info"), dict)
            and isinstance(ann.get("session"), str)
            and isinstance(subs, list)
        )
        if not ok:
            raise ValueError("not a state this shim knows")
        s, a = self.shim, AN.of(self.shim)
        streams = {
            cid: {"tools": bool(on["tools"]), "prompts": bool(on["prompts"])} for cid, on in subs
        }
        s.protocol, s.connection = data["protocol"], data["connection"]
        s.client_info = dict(data["client_info"])
        self.told, self.done = data["digest"], deque(float(t) for t in data["done"])
        a.modern, a.info, a.session = bool(ann["modern"]), dict(ann["info"]), ann["session"]
        a.watching, a.unacknowledged = bool(ann["watching"]), bool(ann["unacknowledged"])
        a.offered = ann["offered"] if isinstance(ann.get("offered"), bool) else None
        a.subs = streams

    def intercept(self, msg: dict[str, Any]) -> bool:
        """Answer the check, on trial only: any other client's request goes to the worker."""
        if not (self.trial and msg.get("method") == CHECK and "id" in msg):
            return False
        s = self.shim
        said = {"root": str(s.src_root), "own": ST.stamp(s.own), "state": self.state()}
        s.write(answer(msg["id"], said))
        return True


def dumps(state: dict[str, Any]) -> str:
    return json.dumps(state, separators=(",", ":"))


def take(env: MutableMapping[str, str]) -> dict[str, Any] | None:
    """The state another process handed on, removed from `env` (no child may see it), or None."""
    text = env.pop(STATE_ENV, None)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    return data if isinstance(data, dict) else {}


def start(shim: Shim, handed: dict[str, Any] | None, stdin: Any, stdout: Any) -> Any:
    """At the shim's start: take over a handed-on connection, and arm the restart when it is on.
    Returns what to read the client from: `stdin` itself unless it is on."""
    r, early = shim.restart, False
    if handed is not None:
        r.trial = handed.get("trial") is True
        try:
            r.adopt(handed)
        except (ValueError, KeyError, TypeError):
            log("hard restart: the connection's state could not be taken over: restart your agent")
        else:
            ST.forget(shim.repo, tools=False)  # the record names the code of the process before
            early = not r.trial and r.told is not None  # the client knows an interface
    shim.out = stdout
    lines = _arm(shim, stdin)
    if early:  # start a worker now, not at the next call. Last: it may ask or announce
        try:
            threading.Thread(target=shim.ensure_worker, daemon=True).start()
        except RuntimeError:
            log("no worker could be started early: the next call starts one")
    return lines


def _arm(shim: Shim, stdin: Any) -> Any:
    r = shim.restart
    if shim.lim["hard_restart"] == OFF:
        return stdin
    if not in_place():
        r.refused = "this system cannot replace a process in place"
        return stdin
    if not (sys.executable and len(r.launch) > 1):
        r.refused = "the shim does not know its own launch command"
        return stdin
    if shim.lim["restart_max"] < 1:
        r.refused = "no restart is allowed ([mcp].shim_restart_max = 0)"
        return stdin
    try:
        r.input = LineInput(stdin.fileno(), r.idle)
    except (OSError, ValueError, AttributeError):
        r.refused = "the client's stream is not a descriptor"
        return stdin
    return r.input


def served(shim: Shim, snap: dict[str, Any]) -> None:
    """The connection is answered from `snap`: the client knows the interface that one is of. A
    snapshot of an older ddflow names none; then the first worker cannot be compared."""
    shim.snapshot = snap
    shim.restart.told = snap.get("interface", shim.restart.told)


def said_hello(shim: Shim, w: Worker, frame: dict[str, Any]) -> None:
    """A worker names its interface, before any request reaches it. When that is another one than
    the client was told of, the snapshot is of the past: from here on the worker answers the lists
    (B491003f1d3)."""
    w.worker_proto, w.digest = frame.get("worker_proto"), str(frame.get("digest", ""))
    if known := clamp(frame.get("limits")):  # the settings of now; ours may be from an old snapshot
        with shim.lock:  # `replace` looks at it last of all, under this lock
            shim.lim = {**DEFAULTS, **known}
    if shim.restart.told not in (None, w.digest):
        shim.snapshot = None
    w.ready.set()


def new_worker(shim: Shim, w: Worker, *, swapped: bool = False) -> None:
    """A worker became current. It started on the files of now, so it cannot tell that the shim's
    own code changed before: look here. When it has another interface than the client was last told
    of (the first one after a restart, or one that follows a worker that died), announce it;
    `swapped`: `hot_swap` does that itself."""
    ST.note_own(shim)
    told, shim.restart.told = shim.restart.told, w.digest
    if told is not None and not swapped:
        AN.of(shim).on_swap({"ok": True, "digest_changed": w.digest != told})
