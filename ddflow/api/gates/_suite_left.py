"""The whole suite and one gate run: said before it starts, or recorded as left to the scheduled run
(split out of `_run`, r-small-files)."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from ...core import outcome as O
from ...services import gates as G
from ...services.gates import measured as R
from ...services.gates import suite_shape as SS
from ..gate_baseline_notice import notify as notify_auto

#: `ddflow ci run --full`: the ci gate's own way to ask for the whole suite.
CI_FULL = re.compile(r"\bci\s+run\b.*\s--full(?=\s|$)", re.S)


def _announce_whole_suite(gdef, scope, say: Callable[[str], None]) -> None:
    """Say that ``gdef`` is about to start a WHOLE suite, and why, before it does: such a run
    takes a large share of the host for a long time, so it is never started silently."""
    if gdef.id == "ci":
        asked = CI_FULL.search(gdef.command or "") is not None
        why = "--full asks for it"
    else:
        asked = scope is not None and scope.scope == "full" and SS._runs_whole_suite(gdef)
        why = scope.why if scope is not None else ""
    if asked:
        say(f"ddflow gate run {gdef.id}: starting the WHOLE suite ({why}): {gdef.command}")


def _red_as_ci(log, cfg, repo, it, gate, reason, ev, gates, forced) -> O.Outcome:
    """Record ``gate`` partial without a run, for ci's own ``reason`` and measurement (``ev``): the
    whole suite failed there only where the base does. An acceptance that measurement carries is told
    as after a run."""
    R.record_measured(
        log, cfg, repo, it, gate, "partial", reason=reason, evidence=ev, gates=gates, forced=forced
    )
    notify_auto(repo, log.agent_id, it.id, gate)
    return O.nothing("gate.run", reason, gate=gate, outcome="partial", evidence=ev, id=it.id)


def _left_to_the_run(log, cfg, repo, it, gate, cwd, scope, gates, forced) -> O.Outcome:
    """Record ``gate`` partial without a run: its whole suite is left to the scheduled run, the
    ci gate having left it there on this very tree (D-deferred-full-suite-2026-12-01)."""
    ev: dict[str, Any] = {**scope.evidence(), "tree_sha": G.tree_identity(cwd)}
    reason = f"awaits the scheduled whole-suite run: {scope.why}"
    R.record_measured(
        log, cfg, repo, it, gate, "partial", reason=reason, evidence=ev, gates=gates, forced=forced
    )
    return O.nothing("gate.run", reason, gate=gate, outcome="partial", evidence=ev, id=it.id)
