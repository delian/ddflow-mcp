"""The lane-backend interface: how a controller starts, steers, reports on, stops and asks the
status of a lane, whatever runs it (CP-backend-iface).

A BACKEND is a registry entry (`BACKENDS`, one `Registry`): the in-process `spawn` engine is the
first; tmux, paseo, orca, http and cloud-agent backends register the same way, with no
change here. It is the level ABOVE the `Lane` transport contract (`adapters.lanes`): that one
drives one agent process; a backend owns a whole lane (claim, worktree, supervisor, end record).

A backend overrides only the verbs it has. Every other verb is answered `unavailable` (exit 2,
`unavailable` in the data), never imitated: a cloud agent that cannot be steered says so.

Foreign-id naming (`docs/ddflow/lane-backend.md`): a backend records the handles it was given
through `api.lane_foreign_id` as ``(backend, kind)`` where ``backend`` is the backend or harness
that owns the handle: `paseo/agent-id`, `tmux/target`, `orca/terminal`, `<harness>/session-id` (the harness name comes from its descriptor).
"""

from __future__ import annotations

from typing import Any

from ...adapters.registry import Registry
from ...core import outcome as O

VERBS = ("start", "steer", "report", "stop", "status", "logs")
SESSION_ID = "session-id"
#: The convention, not a closed list (`foreign_ids.TOKEN` accepts any plain token).
STANDARD_IDS = (
    ("paseo", "agent-id"),
    ("tmux", "target"),
    ("orca", "terminal"),
)


def foreign(owner: str, kind: str) -> tuple[str, str]:
    """The ``(backend, kind)`` pair a handle is recorded under."""
    return owner, kind


def _unavailable(backend: str, verb: str, why: str) -> O.Outcome:
    return O.nothing(f"lane.{verb}", why, unavailable=True, backend=backend, verb=verb)


class BackendBase:
    """Default every verb to unavailable; a backend defines the ones it supports."""

    name = ""

    @property
    def verbs(self) -> frozenset[str]:
        return frozenset(v for v in VERBS if getattr(type(self), v) is not getattr(BackendBase, v))

    def _no(self, verb: str) -> O.Outcome:
        return _unavailable(self.name, verb, f"lane backend {self.name!r} does not support {verb}")

    def start(self, repo: Any, *, template: str, item: str, agent: str = "") -> O.Outcome:
        return self._no("start")

    def steer(self, repo: Any, lane: str, text: str, agent: str = "") -> O.Outcome:
        return self._no("steer")

    def report(self, repo: Any, lane: str, agent: str = "") -> O.Outcome:
        return self._no("report")

    def stop(self, repo: Any, lane: str, agent: str = "") -> O.Outcome:
        return self._no("stop")

    def status(self, repo: Any, lane: str, agent: str = "") -> O.Outcome:
        return self._no("status")

    def logs(self, repo: Any, lane: str, agent: str = "") -> O.Outcome:
        """A daemon's log (DM-supervisors use this one interface); a lane backend may lack it."""
        return self._no("logs")


#: backend name -> backend. A taken name with another definition is refused.
BACKENDS: Registry[BackendBase] = Registry("lane backend")
BACKENDS.lazy("spawn", "ddflow.api.lane_backend:SPAWN")
BACKENDS.lazy("http-session", "ddflow.api.lane_backend_http:HTTP_SESSION")
BACKENDS.lazy("tmux", "ddflow.api.lane_backend_tmux:TMUX")
BACKENDS.lazy("codex-exec", "ddflow.api.lane_backend_codex_exec:CODEX_EXEC")


def backends() -> tuple[str, ...]:
    return tuple(BACKENDS.names())


def backend_for(name: str, verb: str = "start") -> BackendBase | O.Outcome:
    """The backend ``name``, or an unavailable Outcome (for ``verb``) naming those known."""
    if name not in BACKENDS:
        return _unavailable(
            name, verb, f"no lane backend {name!r}; known: {', '.join(backends()) or '(none)'}"
        )
    return BACKENDS[name]


def call(name: str, verb: str, repo: Any, **kw: Any) -> O.Outcome:
    """Run one verb on one backend; an unknown backend or verb is unavailable, not an error."""
    if verb not in VERBS:
        return _unavailable(name, verb, f"no lane verb {verb!r}; known: {', '.join(VERBS)}")
    be = backend_for(name, verb)
    if isinstance(be, O.Outcome):
        return be
    return getattr(be, verb)(repo, **kw)
