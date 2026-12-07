"""The `tmux` lane backend: a lane's supervisor held in a tmux pane (CP-backend-tmux).

Start is the spawn engine's own gate (kill file, `spawn.enabled`, an operator-approved template,
the caps, the claim, the registry): `spawn_run.run` with a tmux launcher in place of the detached
job. The session carries the lane id as its name, on a private per-project socket
(`tmux_plan.socket_name`), and the pane's output is piped to the lane's log from the first byte.
The handle is recorded as the `tmux/target` foreign id.

* ``steer`` types ONE printable line into the pane (`send-keys -l`, then Enter), bounded.
* ``report`` reads the pane back (`capture-pane`), secrets masked; once the session is gone it
  reads the lane's log, so a finished lane still reports.
* ``stop`` is the engine's stop (the supervisor is signalled, the end record is written); a
  session left behind by a supervisor that is gone is killed.
* ``status`` is the engine's, plus whether the session is alive.

What the pane holds is the lane's SUPERVISOR: steered text reaches the lane as far as the thing in
the pane reads its terminal. tmux is reached only through the `Tmux` port (`adapters.tmux`); a
missing program answers `unavailable`, never a pass.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from ..adapters.tmux import Tmux, TmuxCli, TmuxResult
from ..core import outcome as O
from ..infra import fsio
from ..services.lanes import backend as B
from ..services.lanes import registry as REG
from ..services.lanes import tmux_plan as P
from ..services.redact_report import redact_secrets
from . import lane_foreign_ids as LFI
from . import spawn_run
from ._base import _load

DEFAULT_TIMEOUT_S = 10.0


class _Ctx:
    """What one verb needs: the knobs, the adapter and the project's private socket."""

    def __init__(self, repo: Path, cfg: Any, tmux: Tmux | None) -> None:
        sp = cfg.spawn
        self.cfg = cfg
        self.tmux = tmux or TmuxCli(sp.tmux_binary, sp.tmux_scope)
        self.socket = P.socket_name(sp.tmux_socket_prefix, repo)
        self.timeout = sp.tmux_timeout_s if sp.tmux_timeout_s > 0 else DEFAULT_TIMEOUT_S
        self.columns = sp.tmux_columns or 200
        self.rows = sp.tmux_rows or 50

    def run(self, args: list[str]) -> TmuxResult:
        return self.tmux.run(self.socket, args, timeout_s=self.timeout)


def _no(verb: str, why: str) -> O.Outcome:
    return O.nothing(f"lane.{verb}", why, unavailable=True, backend="tmux", verb=verb)


def _with(got: O.Outcome, **data: Any) -> O.Outcome:
    """``got`` with ``data`` added, as a new Outcome (the engine's own is never written to)."""
    return replace(got, data={**got.data, **data})


def _digits(text: str) -> int:
    word = text.strip().split()[0] if text.strip() else ""
    return int(word) if word.isdigit() else 0


def _last(rows: list[str], n: int) -> list[str]:
    """The last ``n`` rows ([] for n <= 0: a slice ``[-0:]`` would be all of them)."""
    return rows[-n:] if n > 0 else []


def _log_tail(path: str, lines: int, limit: int) -> str | None:
    """The last ``lines`` lines of the lane's log, from at most ``limit`` bytes of it: "" when the
    log does not exist yet, None when it exists but cannot be read (not the same as empty)."""
    if limit <= 0:
        return ""
    try:
        raw, size = fsio.read_tail_nofollow(
            path, limit + 1
        )  # one byte of context before the window
    except FileNotFoundError:
        return ""
    except OSError:
        return None
    if size > limit:  # cut: keep from a line start, never a fragment a masker could not recognise
        before, raw = raw[:1], raw[1:]
        if before != b"\n":
            _head, nl, raw = raw.partition(b"\n")
            raw = raw if nl else b""
    return "\n".join(_last(raw.decode("utf-8", "replace").splitlines(), lines))


class TmuxBackend(B.BackendBase):
    name = "tmux"

    def __init__(self, tmux: Tmux | None = None) -> None:
        self._tmux = tmux

    def _ctx(self, repo: Path, agent: str) -> _Ctx:
        return _Ctx(repo, _load(repo, agent)[1], self._tmux)

    def _lane(self, repo: Path, lane: str, verb: str) -> tuple[REG.Entry | None, O.Outcome | None]:
        e = REG.read(repo, lane)
        if e is None or not P.session_for(lane):
            return None, O.failed(f"lane.{verb}", f"no tmux lane {lane!r}")
        return e, None

    # -- start --------------------------------------------------------------------------------
    def start(self, repo: Any, *, template: str, item: str, agent: str = "") -> O.Outcome:
        repo = Path(repo)
        ctx = self._ctx(repo, agent)
        probe = ctx.run(["-V"])
        if not probe.available:
            return _no("start", f"tmux is not available: {probe.err}; nothing was claimed")

        def launch(root: Path, entry: REG.Entry, caller: str) -> O.Outcome:
            return self._launch(ctx, root, entry)

        got = spawn_run.run(repo, template=template, item=item, agent=agent, launcher=launch)
        if got.exit != O.OK:
            return got
        lane = got.data.get("lane", {})
        target = P.handle(ctx.socket, lane.get("id", ""))
        recorded = LFI.lane_foreign_id(repo, lane["id"], "tmux", "target", target, agent=agent).ok
        text = (
            f"{got.data.get('text', '')}\n  attach: {ctx.cfg.spawn.tmux_binary} -L {ctx.socket}"
            f" attach -t ={lane['id']}"
        )
        return _with(
            got, text=text, lane={**lane, "tmux": {"target": target, "foreign_id": recorded}}
        )

    def _launch(self, ctx: _Ctx, repo: Path, entry: REG.Entry) -> O.Outcome:
        session = P.session_for(entry.lane)
        if not session:
            return O.failed("spawn", f"lane id {entry.lane!r} cannot be a tmux session name")
        argv = P.new_session(
            session, columns=ctx.columns, rows=ctx.rows, cwd=str(repo.resolve()),
            command=spawn_run.supervisor_argv(repo, entry.lane),
        )  # fmt: skip
        made = ctx.run(argv)
        if not made.available:
            return _no("start", f"tmux is not available: {made.err}")
        if not made.ok:
            # a refusal made no session; a timeout leaves ownership unknown, so nothing is killed:
            # the exact command is named instead (a session that exists is not provably ours)
            left = self._maybe_left(ctx, session) if made.timed_out else ""
            return O.failed(
                "spawn", f"tmux new-session failed: {made.err.strip() or made.code}{left}"
            )
        try:
            Path(entry.log).touch(mode=0o600, exist_ok=True)
        except OSError:
            pass  # the pipe's own cat creates it; the log is best effort for a report
        for step in (P.pipe_log(session, entry.log), P.release(session)):
            done = ctx.run(step)
            if not done.ok:
                left = self._cleanup(ctx, session)
                why = f"tmux {step[0]} failed: {done.err.strip() or done.code}{left}"
                if not done.available:
                    return _no("start", why)
                return O.failed("spawn", why)
        return O.ok("spawn", pid=_digits(made.out), id="", session=session)

    def _maybe_left(self, ctx: _Ctx, session: str) -> str:
        """What to say when new-session timed out: a session may exist, and only a person may kill it."""
        base = f"{ctx.cfg.spawn.tmux_binary} -L {ctx.socket}"
        return (
            f"; a session may have been created (the engine releases the lane's item): check with "
            f"`{base} has-session -t ={session}`, remove with `{base} kill-session -t ={session}`"
        )

    def _cleanup(self, ctx: _Ctx, session: str) -> str:
        """Kill a half-started session and say honestly what is known: " (the session was killed)",
        or the exact command that kills it when that could not be confirmed."""
        if ctx.run(P.kill_session(session)).ok or ctx.run(P.has(session)).gone:
            return " (no session is left)"
        return (
            f"; the session may still run (the engine releases the lane's item): "
            f"{ctx.cfg.spawn.tmux_binary} -L {ctx.socket} kill-session -t ={session}"
        )

    # -- steer --------------------------------------------------------------------------------
    def steer(self, repo: Any, lane: str, text: str, agent: str = "") -> O.Outcome:
        repo = Path(repo)
        ctx = self._ctx(repo, agent)
        _e, bad = self._lane(repo, lane, "steer")
        if bad is not None:
            return bad
        if why := P.steer_problem(text, ctx.cfg.spawn.tmux_steer_max_bytes):
            return O.refused("lane.steer", why, lane=lane)
        session = P.session_for(lane)
        alive = ctx.run(P.has(session))
        if not alive.available:
            return _no("steer", f"tmux is not available: {alive.err}")
        if not alive.ok and not alive.gone:
            return O.failed(
                "lane.steer",
                f"tmux could not say whether lane {lane} lives: {alive.err.strip() or alive.code}",
            )
        if not alive.ok:
            return O.refused("lane.steer", f"lane {lane} has no live tmux session", lane=lane)
        try:  # two tmux calls: serialised per lane so two steers never interleave their characters
            with fsio.file_lock(repo / REG.DIR / f"{lane}.steer.lock", ctx.timeout):
                for n, step in enumerate((P.type_text(session, text), P.release(session))):
                    done = ctx.run(step)
                    if not done.ok:
                        why = done.err.strip() or done.code
                        partial = (
                            "; the text may already be typed, without its Enter"
                            if n or done.timed_out
                            else ""
                        )
                        if not done.available:
                            return _no("steer", f"tmux is not available: {why}{partial}")
                        return O.failed("lane.steer", f"tmux send-keys failed: {why}{partial}")
        except fsio.LockTimeout:
            return O.failed("lane.steer", f"another steer of lane {lane} is in progress; retry")
        except OSError as exc:
            return O.failed("lane.steer", f"the steer lock of lane {lane} cannot be taken: {exc}")
        return O.ok(
            "lane.steer",
            text=f"typed {len(text.encode())} bytes into lane {lane}'s pane; read the effect with report",
            lane={"id": lane, "bytes": len(text.encode()), "delivery": "typed"},
        )

    # -- report / logs ------------------------------------------------------------------------
    def report(self, repo: Any, lane: str, agent: str = "") -> O.Outcome:
        repo = Path(repo)
        ctx = self._ctx(repo, agent)
        e, bad = self._lane(repo, lane, "report")
        if bad is not None or e is None:
            return bad if bad is not None else O.failed("lane.report", f"no tmux lane {lane!r}")
        lines = ctx.cfg.spawn.tmux_capture_lines
        if lines <= 0:
            return O.refused(
                "lane.report", "spawn.tmux_capture_lines is 0: nothing is read", lane=lane
            )
        session = P.session_for(lane)
        cap = ctx.run(P.capture(session, lines))
        if cap.ok:
            source, text = "pane", "\n".join(_last(P.tidy(cap.out).split("\n"), lines))
        elif not cap.available:
            return _no("report", f"tmux is not available: {cap.err}")
        elif not cap.gone:
            why = cap.err.strip() or cap.code
            return O.failed("lane.report", f"tmux could not read lane {lane}'s pane: {why}")
        else:
            tail = _log_tail(e.log, lines, ctx.cfg.spawn.tmux_log_tail_bytes)
            if tail is None:
                return O.failed(
                    "lane.report", f"the session ended and its log {e.log} cannot be read"
                )
            source, text = "log", P.tidy(tail)
        clean, masked = redact_secrets(text, ctx.cfg)
        return O.ok(
            "lane.report",
            text=clean or "(no output yet)",
            lane={"id": lane, "source": source, "lines": len(clean.split("\n")) if clean else 0,
                  "masked": masked, "alive": source == "pane"},
        )  # fmt: skip

    def logs(self, repo: Any, lane: str, agent: str = "") -> O.Outcome:
        repo = Path(repo)
        e, bad = self._lane(repo, lane, "logs")
        if bad is not None or e is None:
            return bad if bad is not None else O.failed("lane.logs", f"no tmux lane {lane!r}")
        cfg = _load(repo, agent)[1]
        tail = _log_tail(e.log, max(1, cfg.spawn.tmux_capture_lines), cfg.spawn.tmux_log_tail_bytes)
        if tail is None:
            return O.failed("lane.logs", f"the log {e.log} cannot be read")
        clean, masked = redact_secrets(P.tidy(tail), cfg)
        return O.ok(
            "lane.logs", text=clean or "(log is empty)", lane={"id": lane, "masked": masked}
        )

    # -- stop / status ------------------------------------------------------------------------
    def stop(self, repo: Any, lane: str, agent: str = "") -> O.Outcome:
        repo = Path(repo)
        got = spawn_run.stop(repo, lane, agent)
        if got.exit == O.OK or "gone:" not in (got.reason or ""):
            return got
        session = P.session_for(lane)
        if (
            session
        ):  # the supervisor is gone, so the pane has nothing left to run: clear the leftover
            ctx = self._ctx(repo, agent)
            if ctx.run(P.has(session)).ok and ctx.run(P.kill_session(session)).ok:
                return _with(got, tmux_session_killed=True)
        return got

    def status(self, repo: Any, lane: str, agent: str = "") -> O.Outcome:
        repo = Path(repo)
        got = spawn_run.status(repo, lane, agent)
        session = P.session_for(lane)
        if got.exit != O.OK or not session:
            return got
        ctx = self._ctx(repo, agent)
        alive = ctx.run(P.has(session))
        info = {
            "target": P.handle(ctx.socket, session),
            "alive": True
            if alive.ok
            else (False if alive.gone else None),  # None: tmux could not say
        }
        return _with(got, lane={**got.data.get("lane", {}), "tmux": info})


TMUX = TmuxBackend()
