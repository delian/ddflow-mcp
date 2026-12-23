"""A `ddflow ci run` is registered as work in flight, with the started-marker of `gate run`
and a review (`services.gates.running`), so a lane waiting on it is not stopped as idle
(B311d5dcb32)."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from pathlib import Path

from ..services.ci import deferred_run as DR
from ..services.gates import running as RUN

#: The marker's gate for a run that records no `ci` gate (`--command`, an implicit full run, a
#: run of a commit that is no item). It names no gate, so a killed run is swept away silently.
UNRECORDED = "ci-run"


def suite_class(st, item: str) -> str | None:
    """The priority class a ci run of ``item`` names explicitly, or None for the default: the
    holder label by `[suites].class_patterns`, or a surrounding `suite_class("integrator")`
    block, which must still win for an item's run (DX-suite-queue-callers-pass-class)."""
    it = st.items.get(item) if item else None
    return "phase" if it is not None and it.kind == "phase" else None


@contextlib.contextmanager
def in_flight(
    repo: Path,
    cfg,
    item: str,
    nested: str,
    log,
    timeout_s: int | None,
    records: bool,
    held_item: Callable[[Path, str, None], str],
) -> Iterator[None]:
    """Mark ``item``'s run while the block holds, for as long as it may take: the suite-slot
    wait and then the run's budget. With ``records`` the run records the item's `ci` gate, so a
    killed one is swept into `unavailable` for it. A run of no item marks the one item the
    agent of ``log`` holds (``held_item``), whose lane is the one waiting; with neither there is no marker, and
    none under a gate command (``nested``), whose gate already has one.

    Only a liveness mark: no tree identity, so it is never the twin that refuses a `gate run ci`."""
    marker = None
    item = "" if nested else item or held_item(repo, getattr(log, "agent_id", ""), None)
    if item:
        expected = int((timeout_s or DR.budget_s(cfg)) + cfg.ci.suite_wait_s)
        marker = RUN.mark_started(repo, item, "ci" if records else UNRECORDED, expected_s=expected)
    try:
        yield
    finally:
        RUN.clear_started(marker)
