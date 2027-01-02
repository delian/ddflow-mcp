"""What a `ci run` ran under (TS-fullrun-conditions): the interpreter of the tree's venv, the
host's load before and after, and the wall and CPU seconds of each stage.

Kept in the run record (`ci_run`), passing runs included: two runs whose cost differs can then be
compared. A figure that cannot be read is left out, never guessed.

Ports and adapters: the load through `infra.signals.HostSignals` (as the worker count reads it),
the venv's file through `adapters.fsio`; the stage cost is what the command runner measured, and the output what it kept.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from ...adapters import fsio
from ...adapters.env import DEFAULT as ENV
from ...infra import signals as S
from ...infra import worktree as W

_VERSION = re.compile(r"^version(?:_info)?\s*=\s*(\S+)", re.M)

#: The line with which the test runner of a stage, whichever it is, says what it measured: names and
#: numbers, as a JSON object.
_MEASURE = "ddflow-measure: "
#: The longest such line that is kept, and how many of one stage: the first ones.
MEASURE_CHARS = 2000
MAX_MEASURES = 20


def _float(text: str) -> float:
    """``text`` as a number, unless that would make it 0 or infinite when it is not."""
    n = float(text)
    if not math.isfinite(n) or (n == 0 and re.search("[1-9]", text.lower().partition("e")[0])):
        raise ValueError(text)
    return n


def _int(text: str) -> int:
    _float(text)  # no reader of the record holds one of hundreds of digits
    return int(text)


def measured(output: str) -> list[dict[str, float]]:
    """What the measurement lines in a stage's ``output`` say; a malformed one is left out."""
    found: list[dict[str, float]] = []
    for ended in output.split("\n"):  # a name may hold what else `splitlines` cuts at
        line = ended.removesuffix("\r")
        if not line.startswith(_MEASURE) or len(line) > MEASURE_CHARS:
            continue
        try:
            said = json.loads(
                line.removeprefix(_MEASURE),
                parse_float=_float,
                parse_int=_int,
                parse_constant=_float,
            )
        except (ValueError, RecursionError):
            continue
        if said and isinstance(said, dict) and all(type(n) in (int, float) for n in said.values()):
            found.append(said)
        if len(found) == MAX_MEASURES:
            break
    return found


def python_of(tree: Path | None) -> str:
    """The version of the interpreter of ``tree``'s venv -- `.venv`, or where
    `UV_PROJECT_ENVIRONMENT` says `uv run` puts it -- or ""."""
    if tree is None:
        return ""
    venv = ENV.get("UV_PROJECT_ENVIRONMENT") or ".venv"  # absolute stays as given
    try:
        text = fsio.read_text(Path(tree) / venv / "pyvenv.cfg", encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    found = _VERSION.search(text)
    return found[1] if found else ""


def load(source: Any = None) -> float | None:
    """The one-minute load average of the host per core, or None when it cannot be read."""
    per_core = (source or S.HostSignals()).sample().get("load")
    return None if per_core is None else round(per_core, 3)


def bind(scope: Any, facts: dict[str, Any]) -> None:
    """Have what is noted on ``scope`` land in the run record ``facts``."""
    if scope is not None:
        scope.conditions = facts.setdefault("conditions", {})


def note(scope: Any, tree: Path | None, stage: str = "", run: Any = None) -> None:
    """Note on ``scope`` the interpreter the tree has, and the load: before the run (no ``run``),
    or after ``stage``, with what its ``run`` cost. Without a scope there is nowhere to note it."""
    if scope is None:
        return
    got = getattr(scope, "conditions", None)
    if got is None:
        got = scope.conditions = {}
    if version := python_of(tree):
        got["python"] = version
    if (now := load()) is not None:
        got["load_per_core_start" if run is None else "load_per_core_end"] = now
    if run is None:
        return
    cost: dict[str, Any] = {"wall_s": round(run.elapsed_s, 1)}
    used = getattr(run, "resources", None)
    for figure in ("cpu_user_s", "cpu_sys_s"):
        if (seconds := getattr(used, figure, None)) is not None:
            cost[figure] = seconds
    if said := measured(getattr(run, "output", "")):
        cost["measured"] = said
    got.setdefault("stages", {})[stage] = cost


def note_cache(scope: Any, held: dict[str, int] | None) -> None:
    """Note on ``scope`` how many files the run's private bytecode cache held for each Python
    version; nothing for a run without one (None)."""
    if scope is None or held is None:
        return
    if getattr(scope, "conditions", None) is None:
        scope.conditions = {}
    scope.conditions["pycache_files"] = held  # the run record may hold this very dict (`bind`)


def note_checks(scope: Any, seconds: dict[str, float]) -> None:
    """Note on ``scope`` how long each check of the hook stages took, by its id."""
    if scope is None or not seconds:
        return
    if getattr(scope, "conditions", None) is None:
        scope.conditions = {}
    scope.conditions["check_seconds"] = seconds


def _tested(tree: Path) -> dict[str, str]:
    """The commit and the tree the checks run in: ``tested_sha`` and ``tree`` (empty when git
    cannot say, never guessed)."""
    out = W.git(tree, "rev-parse", "HEAD", "HEAD^{tree}")
    names = ("tested_sha", "tree")
    shas = out.out.split() if out.ok else []
    return dict(zip(names, shas, strict=True)) if len(shas) == len(names) else {}


def noting(facts: dict, decide):
    """``decide`` after noting which commit and tree the checks run in (CL-run-events)."""

    def noting(tree):
        facts.update(_tested(tree))
        return decide(tree)

    return noting
