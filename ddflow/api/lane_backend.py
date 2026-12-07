"""The `spawn` lane backend, and the writer of a lane's session id as a foreign id (CP-backend-iface).

`SPAWN` wraps the in-process engine (`spawn --run`, `status`, `stop`, `result`) behind the
`services.lanes.backend` interface; it cannot steer a running lane, so `steer` stays unavailable.
The start gate is the engine's own: an operator-approved template, the kill file, the caps
(`spawn.max_children`, `max_depth`, `max_starts`). `record_session` is what the supervisor calls
when the agent reports its session id.
"""

from __future__ import annotations

from pathlib import Path

from ..core import outcome as O
from ..services.lanes import backend as B
from . import lane_foreign_ids as LFI
from . import spawn_result, spawn_run


class SpawnBackend(B.BackendBase):
    name = "spawn"

    def start(self, repo, *, template, item, agent=""):
        return spawn_run.run(repo, template=template, item=item, agent=agent)

    def stop(self, repo, lane, agent=""):
        return spawn_run.stop(repo, lane, agent)

    def status(self, repo, lane, agent=""):
        return spawn_run.status(repo, lane, agent)

    def report(self, repo, lane, agent=""):
        return spawn_result.result(repo, lane, agent)


SPAWN = SpawnBackend()


def record_session(repo: Path, lane: str, harness: str, session: str, *, agent: str = "") -> bool:
    """Record the agent's session id on ``lane`` as ``<harness>/session-id``. True when it is on
    the ledger (new or already there); False when it was refused (not a plain value, a name that
    is no token). Never raises: a lane must not fail because its handle could not be recorded."""
    try:
        got = LFI.lane_foreign_id(repo, lane, harness, B.SESSION_ID, session, agent=agent)
    except OSError:
        return False
    return got.exit == O.OK
