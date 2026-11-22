"""The one output line that carries an item's `ci run` scope to the gate that records it."""

from __future__ import annotations

import json
import re

#: Printed by `ddflow ci run`, so a gate that only sees the output can record the scope.
MARKER = "ddflow-ci-scope "
_MARKER_LINE = re.compile(rf"^{MARKER}(\{{.*\}})\s*$", re.M)


#: Printed by `ddflow ci run` with what it tested (CL-run-events): the gate that ran it records the
#: JSON as evidence ``ci_run`` (base_sha, tested_sha, tree, scope).
RUN_MARKER = "ddflow-ci-run "
_RUN_LINE = re.compile(rf"^{RUN_MARKER}(\{{.*\}})\s*$", re.M)


def run_line(run: dict) -> str:
    return RUN_MARKER + json.dumps(run, separators=(",", ":"))


def parse_run(output: str) -> dict:
    """The run record a `ci run` printed (the last such line of ``output``), or {}."""
    found = _RUN_LINE.findall(output or "")
    try:
        data = json.loads(found[-1]) if found else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


#: Printed by `ddflow ci run` after it waited for the host suite lock (B1d51fb9da1): the
#: seconds it queued, which the gate that ran it records as evidence ``waited_s``.
WAIT_MARKER = "ddflow-suite-wait "
_WAIT_LINE = re.compile(rf"^{WAIT_MARKER}([0-9]+(?:\.[0-9]+)?)\s*$", re.M)


def wait_line(waited_s: float) -> str:
    return f"{WAIT_MARKER}{waited_s:.6f}"  # fixed notation: `parse_wait` reads no exponent


def parse_wait(output: str) -> float | None:
    """The seconds a `ci run` queued for the suite lock (its last wait line), or None."""
    found = _WAIT_LINE.findall(output or "")
    return float(found[-1]) if found else None


def marker_line(evidence: dict) -> str:
    """The one output line that carries a run's scope to the gate that records it."""
    return MARKER + json.dumps(evidence, separators=(",", ":"))


def parse_marker(output: str) -> dict:
    """The scope a `ci run` printed (the last marker line of ``output``), or {}."""
    found = _MARKER_LINE.findall(output or "")
    try:
        data = json.loads(found[-1]) if found else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


_HOOK_FAILED = re.compile(r"^(?P<name>.+?)\.{3,}.*?Failed(?:\x1b\[[0-9;]*m)*\s*$")


def failed_checks(output: str) -> list[str]:
    """Names of the hooks pre-commit's report says Failed ("ruff check ..... Failed")."""
    found = (_HOOK_FAILED.match(line.strip()) for line in (output or "").splitlines())
    return [m["name"].strip() for m in found if m]
