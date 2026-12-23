"""When a bug the deferred whole-suite run filed may end because its tests stopped failing.

The run files a bug per failing test file and used to leave it open for ever (Bab89950626). A
later pass does not say why: nobody identified a fix, so the closure claims only what was seen,
"failed at A, passes at B in these runs". One pass is not enough (B-invalid-on-one-pass-flaky: a
load flake passed once, was closed and was filed again four times): `[bugs].close_after_passes`
separate runs must pass, and a bug that alternates is flaky and never ends this way.

Pure: the bug record in, the judgement out. The recording and closing are `api.knowledge.bug_passes`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ...config_sections.bugs import BugsConfig
from ...core.records.content import STOPPED_FAILING
from ..deferred import BUG_TITLE


@dataclass(frozen=True)
class Standing:
    """Whether a bug's recorded runs support the closure, and what is missing when not."""

    ready: bool
    passes: int
    needed: int
    why: str


def runs_needed(configured: int) -> int:
    """How many passing runs a closure needs: the knob, or its default when that is 0. Zero is no
    threshold but the switch that turns the AUTOMATIC closure off, which the run reads itself
    (`SuiteRun.credit`); a closure asked for by hand still needs its evidence."""
    return configured or BugsConfig().close_after_passes


def filed_by_run(bug: Any) -> bool:
    """Whether the deferred run filed ``bug``: only such a bug says nothing beyond its tests."""
    return bug.title.startswith(BUG_TITLE)


def file_named(bug: Any) -> str:
    """The failing test file a deferred-run bug's title names."""
    return bug.title.removeprefix(BUG_TITLE).partition(" fails ")[0]


def tests_of(bug: Any) -> list[str]:
    """What must pass: every failing id the bug recorded, else (filed before they were a field)
    those its summary lists, else the file its title names; never nothing."""
    if bug.test_ids:
        return list(bug.test_ids)
    listed = bug.summary.partition("Failing ids: ")[2].split(", ")
    return [i for i in listed if i] or [file_named(bug)]


def standing(bug: Any, needed: int) -> Standing:
    """Judge ``bug`` by its recorded runs alone."""
    n = len(bug.passes)
    if bug.flaky:
        why = "it is flaky: it both failed and passed with nothing shown to have fixed it"
    elif not bug.failed_sha:
        why = "no whole-suite run on record names the commit it failed at"
    elif n < needed:
        why = f"{n} of {needed} passing whole-suite runs since it failed at {bug.failed_sha[:12]}"
    else:
        return Standing(True, n, needed, f"{n} of {needed} passing whole-suite runs")
    return Standing(False, n, needed, why)


def stopped_bug_of(file: str, bugs: Iterable[Any]) -> Any:
    """The bug about ``file`` last closed as stopped failing, or None: a new failure is that bug
    again. One closed as fixed or invalid made another claim, and a new failure is a new bug."""
    held = [
        b
        for b in bugs
        if b.resolution == STOPPED_FAILING and filed_by_run(b) and file_named(b) == file
    ]
    return max(held, key=lambda b: (b.stopped_at, b.id), default=None)
