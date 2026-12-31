#!/usr/bin/env python3
"""The test step of `scripts/release.sh`: the whole suite, then what failed once more, alone.

The suite runs under ddflow's full-suite slot (it says who holds it while it waits) with the worker
count ddflow gives a run (`[ci].workers`, `min_workers`, `max_workers`, the load; `DDFLOW_CI_WORKERS`
overrides it), not one per core. A test that fails again alone stops the release. So does a run that
failed in any way a second run of single tests cannot check. The whole output is kept under
`.ddflow/local/release/`.

Exit 0 the suite passed (tests that failed once and passed alone are listed); 1 it did not; 2 it
could not run.
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ddflow.config import Config
from ddflow.services import suitelock as SL
from ddflow.services import workers as WK

PYTEST = "uv run pytest -q --timeout=420"
#: More failures than this is a broken tree, not a loaded host: they are not run again.
RERUN_MAX = 100
#: pytest's exit status for "tests failed"; any other non-zero one is not a verdict on tests.
TESTS_FAILED = 1


def _run(command: str, repo: Path, log: Path) -> tuple[int, list[str]]:
    """Run ``command`` in ``repo``, showing and keeping its output; (exit status, its lines)."""
    lines: list[str] = []
    with log.open("a", encoding="utf-8") as kept:
        kept.write(f"$ {command}\n")
        sys.stdout.write(f"$ {command}\n")
        with subprocess.Popen(
            command, shell=True, cwd=repo, text=True, errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        ) as proc:  # fmt: skip
            for line in proc.stdout:
                sys.stdout.write(line)
                kept.write(line)
                lines.append(line)
    return proc.returncode, lines


def _suite(command: str, repo: Path, log: Path, cache: Path) -> tuple[int, list[str], list[str]]:
    """``command`` with a cache of its own, and the ids pytest itself recorded as failed."""
    code, lines = _run(f"{command} -o cache_dir={shlex.quote(str(cache))}", repo, log)
    try:
        failed = sorted(json.loads((cache / "v" / "cache" / "lastfailed").read_text("utf-8")))
    except (OSError, ValueError):
        failed = []
    return code, lines, failed


def _named(title: str, ids: list[str]) -> str:
    return "\n".join([f"{title} ({len(ids)}):", *(f"  {i}" for i in ids)])


def _no_second_run(code: int, lines: list[str], failed: list[str], most: int) -> str:
    """Why running the failed tests alone could not settle this run, or ""."""
    if code != TESTS_FAILED:
        return f"pytest exited {code}, which is not a list of failed tests"
    if not failed:
        return "the run failed and recorded no failed test"
    if any(line.startswith("ERROR: ") for line in lines):
        return "the run reported an error of the whole run (see the ERROR: line)"
    if len(failed) > most:
        return f"{len(failed)} tests failed, more than the {most} that are run again"
    return ""


def check(repo: Path, pytest_words: str, tests: str, most: int, log: Path) -> int:
    with tempfile.TemporaryDirectory(prefix="ddflow-release-") as scratch:
        cfg = Config.load(repo)
        with SL.hold(cfg, "release check", scope="unit_tests"):
            command, _ = WK.settle(
                f"{pytest_words} {tests} -n {WK.PLACEHOLDER}", cfg, holding_suite=True
            )
            code, lines, failed = _suite(command, repo, log, Path(scratch) / "first")
            if code == 0:
                return 0
            if why := _no_second_run(code, lines, failed, most):
                print(_named("failed", failed))
                print(f"Failed tests are not run again: {why}.")
                return 1
            print(f"\n== {len(failed)} failed test(s), run once more alone")
            words = " ".join(shlex.quote(i) for i in failed)
            code, _, again = _suite(
                f"{pytest_words} -n 0 {words}", repo, log, Path(scratch) / "again"
            )
    passed = [i for i in failed if i not in again] if code in (0, TESTS_FAILED) else []
    print("\n" + _named("failed, then passed when run alone", passed))
    print(_named("failed again alone", [i for i in failed if i not in passed]))
    return 0 if code == 0 and passed == failed else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", default=".", help="the checkout to test")
    ap.add_argument("--pytest", default=PYTEST, help="how pytest is started")
    ap.add_argument("--tests", default="tests/", help="what the first run tests")
    ap.add_argument("--rerun-max", type=int, default=RERUN_MAX)
    a = ap.parse_args(argv)
    repo = Path(a.repo).resolve()
    kept = repo / ".ddflow" / "local" / "release"
    kept.mkdir(parents=True, exist_ok=True)
    log = kept / f"tests-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.log"
    try:
        code = check(repo, a.pytest, a.tests, a.rerun_max, log)
    except SL.SuiteBusy as busy:
        print(f"the tests did not run: {busy}", file=sys.stderr)
        code = 2
    print(f"full test output: {log}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
