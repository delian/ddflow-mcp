"""The `codex-exec` lane backend: a supervised lane of headless `codex exec --json`
(FL-codex-exec-backend).

The `spawn` backend restricted to the codex harness: start takes a codex template only, and every
verb on a lane refuses a lane of another harness. The start gate, the claim, the supervisor, the
end record and the result are the spawn engine's own. ``steer`` stays unavailable: an exec run
takes one turn from its prompt. See docs/ddflow/codex-lane.md.
"""

from __future__ import annotations

from pathlib import Path

from ..core import outcome as O
from ..services.lanes import codex_exec as CE
from ..services.lanes import launch_template as T
from ..services.lanes import registry as REG
from ._base import _load
from .lane_backend import SpawnBackend


def _foreign(verb: str, what: str) -> O.Outcome:
    why = f"{what} is not a {CE.HARNESS} lane or template: use the spawn lane backend for it"
    return O.refused(f"lane.{verb}", why, refused=[], text=why)


def _other_lane(repo: Path, lane: str, verb: str) -> O.Outcome | None:
    """A refusal when ``lane`` is known and belongs to another harness, else None."""
    e = REG.read(repo, lane)
    return _foreign(verb, f"lane {lane!r}") if e is not None and e.harness != CE.HARNESS else None


class CodexExecBackend(SpawnBackend):
    name = "codex-exec"

    def start(self, repo, *, template, item, agent=""):
        repo = Path(repo)
        cfg = _load(repo, agent)[1]
        found = T.load(repo / cfg.swarm.launch_templates_file, repo)[0].get(template)
        if found is not None and found.harness != CE.HARNESS:
            return _foreign("start", f"template {template!r}")
        return super().start(repo, template=template, item=item, agent=agent)

    def stop(self, repo, lane, agent=""):
        if (no := _other_lane(Path(repo), lane, "stop")) is not None:
            return no
        return super().stop(repo, lane, agent)

    def status(self, repo, lane, agent=""):
        if (no := _other_lane(Path(repo), lane, "status")) is not None:
            return no
        return super().status(repo, lane, agent)

    def report(self, repo, lane, agent=""):
        if (no := _other_lane(Path(repo), lane, "report")) is not None:
            return no
        return super().report(repo, lane, agent)


CODEX_EXEC = CodexExecBackend()
