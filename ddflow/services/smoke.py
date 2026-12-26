"""The smoke gate: a seconds-long pre-gate that runs before any full suite
(D-merge-smoke-gate-accepted-2026-11-11).

Four checks on a tree, each ending ``passed``, ``failed``, ``unavailable`` or ``skipped``:

* ``probe``  -- every module that registers a command family, a config section, an event
  handler or an MCP tool is imported in a fresh interpreter. The list is derived from the
  registries' own directories (`probe_modules`), never kept by hand, so a new family is
  probed the day it is added.
* ``ruff``   -- ``ruff check`` and ``ruff format --check`` on the changed Python files.
* ``bandit`` -- bandit on the changed Python files outside the tests.
* ``tests``  -- the changed or new test files.

A tool that is missing or cannot run, or a budget that ran out, is ``unavailable`` and never
``passed``; whether that refuses is `[smoke].on_unavailable`. A check that ran and failed
always refuses.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from ..adapters import git as G
from ..adapters import proc as P
from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from .gateenv import without_git_identity

PASSED, FAILED, UNAVAILABLE, SKIPPED = "passed", "failed", "unavailable", "skipped"

#: What the registries read to decide a file declares a command family
#: (`surfaces/declared/__init__.py`); `tests/test_smoke_gate.py` holds the two in step.
_HAS_COMMANDS = re.compile(r"^COMMANDS\s*[:=]", re.MULTILINE)

#: Directories whose every module registers something on import: config sections
#: (`@declare`), event handlers and the MCP tool modules.
_REGISTERING_DIRS = ("ddflow/config_sections", "ddflow/core/handlers", "ddflow/surfaces/tools")
_DECLARED = "ddflow/surfaces/declared"

#: pytest's exit code when nothing was collected.
_PYTEST_NO_TESTS = 5

#: Seconds a `git` call that names the changed files may take.
_GIT_TIMEOUT_S = 15

_PROBE_SCRIPT = """
import importlib, json, sys
sys.path.insert(0, sys.argv[1])
failed = {}
for name in sys.argv[2:]:
    try:
        importlib.import_module(name)
    except BaseException as exc:  # a SystemExit at import is a failure too
        failed[name] = f"{type(exc).__name__}: {exc}"[:300]
print(json.dumps(failed))
"""


@dataclass
class Check:
    name: str
    outcome: str
    detail: str = ""


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)
    refuse_unavailable: bool = False
    disabled: bool = False

    @property
    def failing(self) -> list[Check]:
        return [c for c in self.checks if c.outcome == FAILED]

    @property
    def outcome(self) -> str:
        """``failed`` when any check ran and failed (or, under ``on_unavailable = refuse``,
        could not run); ``unavailable`` when one could not run; else ``passed``."""
        if self.failing:
            return FAILED
        if any(c.outcome == UNAVAILABLE for c in self.checks):
            return FAILED if self.refuse_unavailable else UNAVAILABLE
        return PASSED

    @property
    def refused(self) -> bool:
        return self.outcome == FAILED

    def summary(self) -> str:
        if self.disabled:
            return "smoke: disabled ([smoke].enabled = false)"
        return "smoke: " + "; ".join(
            f"{c.name} {c.outcome}" + (f" ({c.detail})" if c.detail else "") for c in self.checks
        )


def _module_name(path: Path, root: Path) -> str:
    rel = path.relative_to(root)
    parts = rel.with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _modules_in(root: Path, directory: str, *, only_commands: bool = False) -> list[str]:
    base = root / directory
    found: list[str] = []
    if not base.is_dir():
        return found
    for entry in sorted(base.iterdir()):
        if entry.name.startswith("__"):
            continue
        if entry.is_file() and entry.suffix == ".py":
            if only_commands and not _HAS_COMMANDS.search(entry.read_text(encoding="utf-8")):
                continue
            found.append(_module_name(entry, root))
        elif entry.is_dir() and (entry / "__init__.py").is_file():
            init = entry / "__init__.py"
            if only_commands and not _HAS_COMMANDS.search(init.read_text(encoding="utf-8")):
                continue
            found.append(_module_name(init, root))
    return found


def probe_modules(root: Path) -> list[str]:
    """Every module a registry imports by scanning a directory, as dotted names, in order.

    Command families (``surfaces/declared``) count when they declare ``COMMANDS``, as the
    registry's own scan decides; config sections, event handlers and tool modules count
    whole. Read from files: an import that fails must not stop the list being made."""
    mods = _modules_in(root, _DECLARED, only_commands=True)
    for directory in _REGISTERING_DIRS:
        mods += _modules_in(root, directory)
    return mods


def _py(changed: list[str], root: Path) -> list[str]:
    return [c for c in changed if c.endswith(".py") and (root / c).is_file()]


def _is_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return path.startswith("tests/") and name.startswith("test_") and name.endswith(".py")


class _Budget:
    def __init__(self, seconds: float, clock: Callable[[], float]) -> None:
        self.clock = clock
        self.end = clock() + seconds

    def left(self) -> float:
        return self.end - self.clock()


def _run(argv: list[str], root: Path, budget: _Budget) -> tuple[P.Captured, str]:
    """Run ``argv`` in the remaining budget; the second value is why it did not run ('')."""
    if budget.left() <= 0:
        return P.Captured(), "budget spent before it started"
    done = P.capture(argv, timeout=budget.left(), cwd=root, env=without_git_identity(root))
    if done.timed_out:
        return done, "budget ran out"
    if not done.ran:
        return done, f"{argv[0]} could not run: {type(done.error).__name__}"
    return done, ""


def _probe(root: Path, budget: _Budget) -> Check:
    mods = probe_modules(root)
    if not mods:
        return Check("probe", UNAVAILABLE, "no registering module found under the root")
    done, why = _run([sys.executable, "-I", "-c", _PROBE_SCRIPT, str(root), *mods], root, budget)
    if why:
        return Check("probe", UNAVAILABLE, why)
    try:
        failed = json.loads((done.stdout or "").strip().splitlines()[-1])
    except (IndexError, ValueError):
        return Check("probe", UNAVAILABLE, "the probe printed no result: " + done.stderr[-200:])
    if failed:
        first = sorted(failed)[0]
        more = f" (+{len(failed) - 1} more)" if len(failed) > 1 else ""
        return Check("probe", FAILED, f"{first} does not import: {failed[first]}{more}")
    return Check("probe", PASSED, f"{len(mods)} modules")


def _ruff(root: Path, files: list[str], command: str, budget: _Budget) -> Check:
    if not files:
        return Check("ruff", SKIPPED, "no changed Python file")
    base = shlex.split(command)
    for args in (["check"], ["format", "--check"]):
        done, why = _run([*base, *args, *files], root, budget)
        if why:
            return Check("ruff", UNAVAILABLE, why)
        if done.returncode == 1:
            return Check("ruff", FAILED, f"ruff {args[0]}: " + _head(done.stdout + done.stderr))
        if done.returncode != 0:
            return Check("ruff", UNAVAILABLE, f"ruff {args[0]} exited {done.returncode}")
    return Check("ruff", PASSED, f"{len(files)} file(s)")


def _bandit(root: Path, files: list[str], command: str, budget: _Budget) -> Check:
    files = [f for f in files if not f.startswith("tests/")]
    if not files:
        return Check("bandit", SKIPPED, "no changed source file")
    done, why = _run([*shlex.split(command), *files], root, budget)
    if why:
        return Check("bandit", UNAVAILABLE, why)
    out = done.stdout + done.stderr
    if done.returncode == 0:
        return Check("bandit", PASSED, f"{len(files)} file(s)")
    if done.returncode == 1 and "Issue:" in out:  # findings; any other exit is a broken run
        found = [ln.strip() for ln in out.splitlines() if "Issue:" in ln or "Location:" in ln]
        return Check("bandit", FAILED, " | ".join(found[:4])[:600])
    return Check("bandit", UNAVAILABLE, f"bandit exited {done.returncode}: {_tail(out)}")


def _tests(root: Path, changed: list[str], command: str, budget: _Budget) -> Check:
    files = [c for c in _py(changed, root) if _is_test(c)]
    if not files:
        return Check("tests", SKIPPED, "no changed test file")
    done, why = _run([*shlex.split(command), *files], root, budget)
    if why:
        return Check("tests", UNAVAILABLE, why)
    if done.returncode == 0:
        return Check("tests", PASSED, f"{len(files)} file(s)")
    if done.returncode in (1, 2):
        return Check("tests", FAILED, _tail(done.stdout + done.stderr))
    if done.returncode == _PYTEST_NO_TESTS:
        return Check("tests", SKIPPED, "no test collected")
    return Check("tests", UNAVAILABLE, f"pytest exited {done.returncode}")


def _head(text: str, lines: int = 6) -> str:
    """The first lines: a linter names the rule and the file before its summary."""
    return " | ".join(ln.strip() for ln in text.strip().splitlines()[:lines])[:600]


def _tail(text: str, lines: int = 6) -> str:
    return " | ".join(text.strip().splitlines()[-lines:])[:600]


def run(
    root: Path,
    changed: list[str],
    smoke,
    *,
    clock: Callable[[], float] | None = None,
) -> Report:
    """Run the smoke checks on ``root`` for the ``changed`` paths; ``smoke`` is `[smoke]`.

    Never raises for a check's own trouble: that is the check's ``unavailable``."""
    report = Report(refuse_unavailable=smoke.on_unavailable == "refuse")
    if not smoke.enabled:
        report.disabled = True
        return report
    budget = _Budget(smoke.budget_s, clock or CLOCK.monotonic)
    files = _py(changed, root)
    if smoke.probe:
        report.checks.append(_probe(root, budget))
    report.checks.append(_ruff(root, files, smoke.ruff_command, budget))
    report.checks.append(_bandit(root, files, smoke.bandit_command, budget))
    report.checks.append(_tests(root, changed, smoke.test_command, budget))
    return report


def changed_files(root: Path, base: str) -> list[str]:
    """Paths changed in ``root`` since ``base``, as the work tree stands: committed,
    modified and untracked. The index alone is not checked; a merge lands the work tree.

    Empty when git cannot say (the checks that need files then skip; the probe still runs)."""
    tracked = G.paths(root, "diff", "--name-only", "--diff-filter=d", base, timeout=_GIT_TIMEOUT_S)
    untracked = G.files(root, "untracked", timeout=_GIT_TIMEOUT_S)
    return sorted({*(tracked or []), *(untracked or [])})


def run_configured(
    root: Path,
    base: str,
    cfg,
    *,
    clock: Callable[[], float] | None = None,
) -> Report:
    """The entry a merge or ci calls: smoke on ``root`` for what changed since ``base``,
    every knob read from ``cfg.smoke`` (the whole `Config`)."""
    s = cfg.smoke
    knobs = SimpleNamespace(
        enabled=s.enabled,
        budget_s=s.budget_s,
        on_unavailable=s.on_unavailable,
        probe=s.probe,
        ruff_command=s.ruff_command,
        bandit_command=s.bandit_command,
        test_command=s.test_command,
    )
    return run(root, changed_files(root, base), knobs, clock=clock)


def main(argv: list[str] | None = None) -> int:
    """``python -m ddflow.services.smoke [BASE]``: smoke the current directory against
    ``BASE`` (default ``main``). Exit 0 passed, 1 failed, 2 unavailable."""
    args = sys.argv[1:] if argv is None else argv
    root = Path.cwd()
    report = run_configured(root, args[0] if args else "main", Config.load(root))
    sys.stdout.write(report.summary() + "\n")
    return {PASSED: 0, FAILED: 1}.get(report.outcome, 2)


if __name__ == "__main__":
    raise SystemExit(main())
