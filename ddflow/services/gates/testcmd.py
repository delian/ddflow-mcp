"""How a project runs its tests, and what its runner prints.

One home for four questions that onboarding and the unit_tests gate used to answer each
for itself: which runner the project uses (`detect`), whether it runs on one core and the
parallel command to suggest, and how a runner's verdict lines read (`summary_lines`,
`counts_of`, `last_count_line`) -- B-uni-onboard-testcmd.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import logblobs as LB
from ..testrunner import PYTEST, resolve
from ..testrunner import counts as TL
from ..testrunner.counts import _COUNT, _VERDICT, counts_of, last_count_line  # noqa: F401
from ..testrunner.pyproject import (  # noqa: F401
    _COMMENT,
    _PY_MANIFESTS,
    _PYTEST,
    _PYTEST_NAME,
    _XDIST_CHOSEN,
    declares_xdist,
    runs_pytest_serially,
    uses_pytest,
)
from .deferred_outcome import settle_deferred
from .defs import GateDef

# -- what a runner prints -------------------------------------------------------------

#: A test runner's own verdict lines, wherever in the output they fall: pytest's
#: `=== 3 failed, 112 passed in 4.2s ===` banners (bare under `-q`), unittest's `Ran 12 tests in 0.1s`
#: and `FAILED (failures=2)` / `OK (skipped=1)`.
_SUMMARY_LINE = re.compile(
    rf"=+ .*\b({_VERDICT[1:-1]}|no tests ran)\b.* =+"
    # pytest -q: the same verdicts, with no banner
    rf"|(\d+ {_VERDICT}\b.*|no tests ran) in \d[\d.]*s\b.*"
    r"|Ran \d+ tests? in \S+"
    r"|(OK|FAILED) \(.*\)"
)
#: How many summary lines are kept: the first and last half of them when there are more.
MAX_SUMMARY_LINES = 20


def summary_lines(out: str) -> list[str]:
    """The suite's own verdict lines from the WHOLE output, not the tail."""
    found = [ln.strip() for ln in out.splitlines() if _SUMMARY_LINE.fullmatch(ln.strip())]
    if len(found) <= MAX_SUMMARY_LINES:
        return found
    half = MAX_SUMMARY_LINES // 2
    return [*found[:half], f"... {len(found) - 2 * half} more ...", *found[-half:]]


def coverage_of(evidence: dict) -> str:
    """The counts a partial gate's ``summary`` lines declare -- "16 failed, 572 passed" --
    or "" when they declare none (the caller says "unknown"). The runs of one
    output are added up (the suite, then the whole-tree checks); a line printed twice, its time
    included, is one run told twice."""
    counts: Counter[str] = Counter()
    for line in dict.fromkeys(evidence.get("summary") or []):
        counts.update(counts_of(line))
    return ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))


# -- a test gate that uses one core --------------------------------------------------
#
# Measured on this repository (research R537ed343e7): the unit_tests gate ran pytest
# serially in 49 minutes on a 192-core machine, and in under a minute with pytest-xdist.
# Every per-item gate waited on that, so the cheapest speed-up in the workflow was a flag.


def _named_in(root: Path) -> list[str]:
    """The manifests (relative names) whose text, comments removed, names pytest."""
    names = [*_PY_MANIFESTS, *sorted(p.name for p in root.glob("requirements*.txt"))]
    return [n for n in names if _PYTEST_NAME.search(_COMMENT.sub("", file_text(root / n)))]


def suggested_test_command(root: Path) -> str:
    """The unit_tests command to propose from the project's own files, "" when none says."""
    if uses_pytest(root):
        return "pytest -q -n auto" if declares_xdist(root) else "pytest -q"
    found = detect(root)
    return "" if found is None or found.family == "python" else found.command


def parallel_test_advice(command: str, root: Path) -> str:
    """One sentence when ``command`` runs pytest on one core, else ""."""
    if not runs_pytest_serially(command):
        return ""
    serial_ok = "`-p no:xdist` records that serial is deliberate"
    if declares_xdist(root):
        return (
            "runs pytest on ONE core although pytest-xdist is declared: add `-n auto` "
            f"(on a very large machine a fixed `-n N` can be faster); {serial_ok}."
        )
    return (
        "runs pytest on ONE core: declare pytest-xdist (e.g. `uv add --dev pytest-xdist`) "
        f"and add `-n auto`; {serial_ok}."
    )


# -- which runner a project has -------------------------------------------------------


@dataclass(frozen=True)
class Runner:
    """How this project runs its tests, and where that was read from."""

    family: str  #: python | node | make | rust | go
    command: str  #: base command WITHOUT a worker count
    evidence: str  #: the file that said so
    workers: str = ""  #: e.g. "-n 12", when parallelism applies and is declared


def file_text(path: Path) -> str:
    return path.read_text("utf-8", errors="replace") if path.is_file() else ""


def _python_runner(root: Path) -> Runner | None:
    """pytest, where the project's files name or hold it."""
    pyproject = root / "pyproject.toml"
    text = file_text(pyproject)
    tests = root / "tests"
    in_tree = (
        (root / "pytest.ini").is_file()
        or (root / "conftest.py").is_file()
        or (root / "tox.ini").is_file()
        or (tests.is_dir() and any(tests.glob("test_*.py")))
    )
    if not (in_tree or uses_pytest(root)):
        return None
    if "[tool.pytest.ini_options]" in text:
        evidence = str(pyproject)
    elif in_tree:
        evidence = "tests/ + conftest"
    else:  # pytest is only NAMED, by a manifest: say which one
        evidence = next(str(root / m) for m in _named_in(root))
    workers = ""
    if declares_xdist(root):
        # Several agents run this gate at once, so a count that saturates the box is
        # the wrong answer (`auto` included); a quarter of the cores leaves room.
        workers = f"-n {max(2, (os.cpu_count() or 4) // 4)}"
    base = "uv run pytest" if (root / "uv.lock").is_file() else "python -m pytest"
    return Runner("python", base, evidence, workers)


def detect(root: Path) -> Runner | None:
    """How this project runs its tests, from its own files; None when nothing says.

    The evidence path is part of the answer: the operator is being asked to trust a
    command, and a command with no file behind it is a guess. Whether pytest is in use and
    whether xdist is declared are `uses_pytest` / `declares_xdist`'s answers, the same the
    unit_tests gate gives (a project that declares them in `requirements-dev.txt` is not
    told otherwise here).
    """
    root = Path(root)
    if found := _python_runner(root):
        return found
    for manifest_file, family, command in (
        ("Cargo.toml", "rust", "cargo test"),
        ("go.mod", "go", "go test ./..."),
    ):
        if (root / manifest_file).is_file():
            return Runner(family, command, str(root / manifest_file))
    package = root / "package.json"
    if package.is_file():
        try:
            manifest = json.loads(file_text(package))
        except json.JSONDecodeError:
            manifest = {}
        scripts = manifest.get("scripts") or {} if isinstance(manifest, dict) else {}
        if isinstance(scripts, dict) and scripts.get("test"):
            return Runner("node", "npm test --silent", str(package))
    makefile = root / "Makefile"
    if re.search(r"^test:", file_text(makefile), re.M):
        return Runner("make", "make test", str(makefile))
    return None


# -- how many tests a gate's command counted (B748641defa) ---------------------------------------
#
# Ports and adapters: no new port and no IO of its own. The text of a finished run comes from the
# command runner; which runner a project uses is read by `testrunner` (its config and manifests).


def _test_runner(gdef: GateDef, cfg: Any, cwd: Path) -> str:
    """What the gate's command runs its tests with, for `counts.judge`: "pytest", "other", "" for a
    gate that need not run any (a `ci` run judges its own stages)."""
    if gdef.id == "ci":
        return ""
    runner = resolve(gdef.command, cfg, cwd)
    if runner is PYTEST or (gdef.id == "unit_tests" and runner is None and uses_pytest(cwd)):
        return "pytest"
    return "other" if runner is not None or gdef.id == "unit_tests" else ""


def _count_tests(gdef: GateDef, cfg: Any, cwd: Path, out: str, ev: dict[str, Any], judged):
    """``judged`` (outcome, reason), or unavailable for a pass whose tests are missing or not shown;
    the numbers go into ``ev`` whatever the outcome (B0bfa32c361)."""
    tests, missing = TL.judge(out, _test_runner(gdef, cfg, cwd), probe=gdef.id != "unit_tests")
    if tests:
        ev["tests"] = tests
    if gdef.id == "ci":  # a deferred run's pass awaits the scheduled whole-suite run
        outcome, later = settle_deferred(str(judged[0]), LB.value(ev, "ci_scope"))
        judged = (outcome, later or judged[1])
    if missing and judged[0] in ("passed", "partial"):
        return "unavailable", missing
    return judged
