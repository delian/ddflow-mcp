"""How many tests a gate's command counted, and that a run which lost some is no pass (B748641defa).

Ports and adapters: no new port and no IO of its own. The text of a finished run comes from the
command runner; which runner a project uses is read by `testrunner` (its config and manifests).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .. import logblobs as LB
from ..testrunner import PYTEST, resolve
from ..testrunner import tally as TL
from ..testrunner.pyproject import uses_pytest
from .deferred_outcome import settle_deferred
from .defs import GateDef

#: pytest asked for the ids only.
_COLLECTS = re.compile(r"(?:^|\s)--(?:co|collect-only)(?:\s|$)")


def _test_runner(gdef: GateDef, cfg: Any, cwd: Path) -> str:
    """What the gate's command runs its tests with, for `tally.judge`: "pytest", "other", "" for a
    gate that need not run any: a `ci` run judges its own stages, a probe only asks for the ids."""
    if gdef.id == "ci" or (gdef.id != "unit_tests" and _COLLECTS.search(gdef.command)):
        return ""
    runner = resolve(gdef.command, cfg, cwd)
    if runner is PYTEST or (gdef.id == "unit_tests" and runner is None and uses_pytest(cwd)):
        return "pytest"
    return "other" if runner is not None or gdef.id == "unit_tests" else ""


def _count_tests(gdef: GateDef, cfg: Any, cwd: Path, out: str, ev: dict[str, Any], judged):
    """``judged`` (outcome, reason), or unavailable for a pass whose tests are missing or not shown;
    the numbers go into ``ev`` whatever the outcome (B0bfa32c361)."""
    tests, missing = TL.judge(out, _test_runner(gdef, cfg, cwd))
    if tests:
        ev["tests"] = tests
    if gdef.id == "ci":  # a deferred run's pass awaits the scheduled whole-suite run
        outcome, later = settle_deferred(str(judged[0]), LB.value(ev, "ci_scope"))
        judged = (outcome, later or judged[1])
    if missing and judged[0] in ("passed", "partial"):
        return "unavailable", missing
    return judged
