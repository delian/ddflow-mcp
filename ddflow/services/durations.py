"""Per-test and per-file durations of test runs (SEG-durations-record).

A run's junit report is folded into ``.ddflow/local/durations.json``::

    {"schema": "durations@1", "run": 12,
     "tests": {"tests.test_a.test_one": {"s": [1.5, 1.4], "at": 12}},
     "files": {"tests/test_a.py": {"s": [2.75], "at": 12}}}

``s`` holds the newest ``[suites].durations_keep`` runs' seconds (a parametrized test is one id:
its cases add up within a run); ``at`` is the run counter of the last measurement, so a file over
``[suites].durations_max_mb`` drops the longest unmeasured first. A report that is missing or
unreadable records ``unavailable`` and leaves the store untouched: a missing time is never a zero.

The ``ci`` run wraps itself in :func:`capturing`; each test stage asks :func:`stage_env` for the
environment that makes its pytest write a junit report, and leaving the block folds them all.
"""

from __future__ import annotations

import contextlib
import json
import shlex
import statistics
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from ddflow.adapters.env import DEFAULT as ENV
from ddflow.infra import fsio
from ddflow.services.perf import testtimes

NAME = "durations.json"
SCHEMA = "durations@1"
_MB = 1024 * 1024
_ERRORS = (OSError, ValueError, SyntaxError)  # ElementTree.ParseError is a SyntaxError


def path(repo: Path | str) -> Path:
    return Path(repo) / ".ddflow" / "local" / NAME


def _empty() -> dict[str, Any]:
    return {"schema": SCHEMA, "run": 0, "tests": {}, "files": {}}


def _clean_rows(rows: dict[str, Any]) -> dict[str, Any]:
    """Only the well-formed rows: a list of numbers and a counter. A bad row is dropped."""
    out: dict[str, Any] = {}
    for key, row in rows.items():
        samples = row.get("s") if isinstance(row, dict) else None
        if isinstance(samples, list) and all(
            isinstance(x, int | float) and not isinstance(x, bool) for x in samples
        ):
            at = row.get("at")
            out[str(key)] = {
                "s": samples,
                "at": at if isinstance(at, int) and not isinstance(at, bool) else 0,
            }
    return out


def load(repo: Path | str) -> dict[str, Any]:
    """The store, or an empty one when it is absent or corrupt (a bad file or row never blocks a
    run): only well-formed rows survive."""
    try:
        data = json.loads(path(repo).read_text())
    except (OSError, ValueError):
        return _empty()
    if not (isinstance(data, dict) and isinstance(data.get("tests"), dict)):
        return _empty()
    if not isinstance(data.get("files"), dict):
        return _empty()
    run = data.get("run")
    return {
        "schema": SCHEMA,
        "run": run if isinstance(run, int) and not isinstance(run, bool) else 0,
        "tests": _clean_rows(data["tests"]),
        "files": _clean_rows(data["files"]),
    }


def _size(data: dict[str, Any]) -> int:
    return len(json.dumps(data, separators=(",", ":")))


def _trim(data: dict[str, Any], max_bytes: int) -> None:
    """Drop the longest-unmeasured ids and files until the file fits."""
    if _size(data) <= max_bytes:
        return
    rows = [(v.get("at", 0), kind, k) for kind in ("tests", "files") for k, v in data[kind].items()]
    rows.sort()
    for _at, kind, key in rows:
        del data[kind][key]
        if _size(data) <= max_bytes:
            return


def _fold_in(data: dict[str, Any], kind: str, key: str, seconds: float, keep: int) -> None:
    row = data[kind].setdefault(key, {"s": [], "at": 0})
    row["s"] = [*[float(x) for x in row.get("s", [])], round(seconds, 4)][-keep:]
    row["at"] = data["run"]


def record_cases(repo: Path | str, cases: list[testtimes.TestCase], *, cfg: Any) -> dict[str, Any]:
    timed = [c for c in cases if c.duration_s is not None]
    if not timed:
        return {"status": "unavailable", "reason": "the report carried no test times"}
    per_test: dict[str, float] = defaultdict(float)
    per_file: dict[str, float] = defaultdict(float)
    for c in timed:
        per_test[c.test_id] += c.duration_s
        per_file[c.file] += c.duration_s
    keep, max_bytes = int(cfg.suites.durations_keep), int(float(cfg.suites.durations_max_mb) * _MB)
    target = path(repo)
    target.parent.mkdir(parents=True, exist_ok=True)
    with fsio.file_lock(target.with_suffix(".lock"), 10.0):
        data = load(repo)
        data["run"] = int(data.get("run", 0)) + 1
        for key, seconds in per_test.items():
            _fold_in(data, "tests", key, seconds, keep)
        for key, seconds in per_file.items():
            _fold_in(data, "files", key, seconds, keep)
        _trim(data, max_bytes)
        fsio.replace_text(target, json.dumps(data, separators=(",", ":")), fsync=False)
    return {"status": "recorded", "tests": len(per_test), "files": len(per_file)}


def record_junit(repo: Path | str, xml: str, *, gate: str, cfg: Any) -> dict[str, Any]:
    """Fold one junit report (text) in. ``gate`` names the series for the caller's evidence."""
    if not cfg.suites.record_durations:
        return {"status": "off", "gate": gate}
    try:
        got = record_cases(repo, testtimes.parse_junit(xml), cfg=cfg)
    except fsio.LockTimeout:
        return {"status": "unavailable", "reason": "the durations store is locked", "gate": gate}
    except _ERRORS as exc:
        return {"status": "unavailable", "reason": f"unreadable report: {exc}", "gate": gate}
    return {**got, "gate": gate}


def record_report(repo: Path | str, report: Path | str, *, gate: str, cfg: Any) -> dict[str, Any]:
    if not cfg.suites.record_durations:
        return {"status": "off", "gate": gate}
    try:
        xml = Path(report).read_text()
    except (OSError, ValueError):  # a missing file, or one that is not text
        return {"status": "unavailable", "reason": "no readable junit report", "gate": gate}
    return record_junit(repo, xml, gate=gate, cfg=cfg)


def file_seconds(repo: Path | str) -> dict[str, float]:
    """The duration of each test file: the median of its kept runs. For tiers, shards and the
    queue's cost prediction."""
    return {
        k: float(statistics.median(v["s"])) for k, v in load(repo)["files"].items() if v.get("s")
    }


def test_seconds(repo: Path | str) -> dict[str, float]:
    return {
        k: float(statistics.median(v["s"])) for k, v in load(repo)["tests"].items() if v.get("s")
    }


def predicted_serial_s(repo: Path | str) -> float:
    """Seconds one worker would need for every recorded file; 0.0 (unknown) with none."""
    return sum(file_seconds(repo).values())


class Capture:
    """One run's junit reports: a directory, one report path per test stage."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.reports: list[Path] = []
        self.status: dict[str, Any] = {"status": "unavailable", "reason": "no test stage ran"}

    def next_report(self) -> Path:
        report = self.directory / f"junit-{len(self.reports)}.xml"
        self.reports.append(report)
        return report


_CURRENT: ContextVar[Capture | None] = ContextVar("ddflow_durations_capture", default=None)


def stage_env() -> dict[str, str]:
    """The environment that makes one test stage's pytest write a junit report: its own
    ``PYTEST_ADDOPTS`` plus ``--junitxml``. Empty outside :func:`capturing` or with recording off."""
    cap = _CURRENT.get()
    if cap is None:
        return {}
    have = ENV.get("PYTEST_ADDOPTS", "") or ""
    return {"PYTEST_ADDOPTS": f"{have} --junitxml={shlex.quote(str(cap.next_report()))}".lstrip()}


@contextlib.contextmanager
def capturing(repo: Path | str, cfg: Any, *, gate: str) -> Iterator[Capture | None]:
    """Collect the junit reports of the test stages run inside, fold them in on leaving."""
    if not cfg.suites.record_durations:
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="ddflow-junit-") as tmp:
        cap = Capture(Path(tmp))
        token = _CURRENT.set(cap)
        try:
            yield cap
        finally:
            _CURRENT.reset(token)
            cap.status = _fold_reports(repo, cap, gate, cfg)


def _fold_reports(repo: Path | str, cap: Capture, gate: str, cfg: Any) -> dict[str, Any]:
    cases: list[testtimes.TestCase] = []
    missing = 0
    for report in cap.reports:
        try:
            cases += testtimes.parse_junit(report.read_text())
        except _ERRORS:
            missing += 1  # e.g. the hooks stage runs no pytest: expected, but said
    if not cases:
        return {"status": "unavailable", "reason": "no junit report was written", "gate": gate}
    try:
        got = record_cases(repo, cases, cfg=cfg)
    except (*_ERRORS, fsio.LockTimeout) as exc:
        return {"status": "unavailable", "reason": f"not recorded: {exc}", "gate": gate}
    return {**got, "gate": gate, "reports_missing": missing}
