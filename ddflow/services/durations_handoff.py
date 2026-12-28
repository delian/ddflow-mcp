"""A lane's test times, on their way to the project's store (Bfe8d5ff2a2).

A gate runs the branch's own ddflow, and a branch nobody has reviewed writes nothing in the real
project (`adapters.unreviewed`). So its `ci` run leaves the times in a file that the installed
ddflow, which started the gate, named in the lane's own temporary folder (`ENV_VAR`); that one
reads them (:func:`collect`) and folds them into `durations.json`.

The file is the word of unreviewed code. One value that is not what it must be refuses all of it.
What passes can still be a wrong time for a test that exists: the store keeps several runs of each.
A version of a test file it names counts only when the lane or the project has the file like that;
the times of any other are kept as those of a run that names none.

Ports and adapters: a service over the ports there are (git's file listing, the environment, the
processor count, atomic files) and the guard's own `active`; it adds none.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from ..adapters import git as G
from ..adapters import unreviewed
from ..adapters.env import DEFAULT as ENV
from ..adapters.fs import read_regular_file_nofollow
from ..adapters.proc import cpu_count
from ..infra import fsio
from ..infra import worktree as W
from .perf.testtimes import TestCase
from .testrunner.testfiles import is_test_file

ENV_VAR = "DDFLOW_DURATIONS_HANDOFF"
SCHEMA = "durations-handoff@1"
_MB = 1024 * 1024


class _Refused(ValueError):
    """Why the file is not believed."""


def needed(repo: Path | str) -> bool:
    """Whether this process is a branch's ddflow and ``repo`` the project it may not write."""
    guard = unreviewed.active()
    return guard is not None and Path(repo).resolve() == guard.primary


def leave(
    timed: dict[tuple[str, str], float], throttled: float | None, versions: Mapping[str, str]
) -> dict[str, Any]:
    """Leave one run's times, (file, test id) -> seconds, and the versions of those files, for the
    ddflow that started the gate."""
    where = ENV.get(ENV_VAR, "")
    if not where:
        return {
            "status": "unavailable",
            "reason": "not recorded: this is a branch's ddflow, which writes nothing in the "
            "project; a gate records them (`ddflow gate run <item> ci`)",
        }
    cases = [[file, test, round(seconds, 4)] for (file, test), seconds in sorted(timed.items())]
    doc: dict[str, Any] = {"schema": SCHEMA, "throttled": throttled, "cases": cases}
    if named := {file: versions[file] for file, _ in sorted(timed) if file in versions}:
        doc["versions"] = named
    fsio.atomic_write(Path(where), json.dumps(doc))
    return {"status": "handed over", "tests": len(cases)}


def _number(value: Any, most: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _Refused("a time that is not a number")
    if not 0 <= value <= most:  # nor is a NaN, an infinity or a number of a hundred digits
        raise _Refused(f"a time outside 0 to {most:g}")
    return float(value)


def _read(left: Path, most_bytes: int) -> Any:
    """The document, from one open file: what is judged is what is read."""
    raw = read_regular_file_nofollow(left, limit=most_bytes + 1)
    if raw is None:
        raise _Refused("it is not a plain file that stayed in its place")
    if len(raw) > most_bytes:
        raise _Refused("it is larger than [suites].durations_max_mb")
    return json.loads(raw)


def _named(doc: dict[str, Any]) -> dict[str, str]:
    """The versions the file names; an older ddflow's names none."""
    named = doc.get("versions", {})
    if not isinstance(named, dict) or not all(isinstance(v, str) for v in named.values()):
        raise _Refused("versions that are not a name for each file")
    return named


def _checked(doc: Any, most_s: float) -> tuple[list[TestCase], float | None]:
    if not isinstance(doc, dict) or doc.keys() - {"versions"} != {"schema", "throttled", "cases"}:
        raise _Refused("it is not a record of test times")
    if doc["schema"] != SCHEMA or not isinstance(doc["cases"], list):
        raise _Refused("it is not a record of test times this version reads")
    share = None if doc["throttled"] is None else _number(doc["throttled"], 1.0)
    cases = []
    for row in doc["cases"]:
        match row:
            case [str() as file, str() as test, seconds]:
                pass
            case _:
                raise _Refused("a row that is not a file, a test and a time")
        module = file.removesuffix(".py").replace("/", ".") + "."
        if not test.isprintable() or not test.startswith(module):
            raise _Refused("a test that is not one of its file")
        cases.append(TestCase(test, file, _number(seconds, most_s)))
    _number(sum(c.duration_s or 0.0 for c in cases), most_s)
    return cases, share


def collect(
    left: Path,
    cwd: Path,
    cfg: Any,
    *,
    elapsed_s: float,
    record: Callable[..., dict[str, Any]],
    version: Callable[[Path, str], str],
) -> str:
    """Fold in, with ``record`` (`durations.record_cases`), what a gate's command left at ``left``
    within ``elapsed_s`` seconds, for the project of the worktree ``cwd`` (``version`` is
    `durations.version_at`): what was recorded, or why nothing was; "" when it left nothing or
    `[suites].record_durations` is off. Files the project does not have (a branch's new tests) are
    left out: their times come once they landed."""
    if not cfg.suites.record_durations:
        return ""
    try:
        left.lstat()
    except FileNotFoundError:
        return ""
    except OSError as exc:  # there, or not to be told: never "nothing left"
        return f"not recorded: {exc}"[:200]
    try:
        doc = _read(left, int(float(cfg.suites.durations_max_mb) * _MB))
        # All tests together take no longer than all processors together had.
        cases, share = _checked(doc, max(1.0, elapsed_s) * max(1, cpu_count()))
        named = _named(doc)
        repo = W.repo_root(cwd)
        known = G.files(repo, "tracked", pathspec=("*.py",))
        if known is None:
            raise _Refused("git could not list the project's files")
        mine = set(known)
        kept = [c for c in cases if c.file in mine and is_test_file(c.file)]
        files = {c.file for c in kept} & named.keys()
        there = {f: named[f] for f in files if named[f] in (version(cwd, f), version(repo, f))}
        got = record(repo, kept, cfg=cfg, throttled=share, versions=there)
    except (OSError, ValueError, RecursionError, G.GitError, fsio.LockTimeout) as exc:
        return f"not recorded: {exc}"[:200]
    if got["status"] != "recorded":
        return f"not recorded: {got['reason']}"
    out, odd = len(cases) - len(kept), len(files) - len(there)
    return (
        f"recorded: {got['tests']} test(s)"
        + (f"; {out} left out, of files that are no tests the project has" if out else "")
        + (f"; {odd} file(s) with no version the lane or the project has" if odd else "")
    )
