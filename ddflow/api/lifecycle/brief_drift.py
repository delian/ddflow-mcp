"""The two "your picture of the code is old" lines of `ddflow brief` (DX-drift-notice-brief).

* ``moved``: the one-line "main moved: ..." notice of the item's own tree, from the one drift
  calculation (`services.drift_notice`), said once per change of the base's tip on this surface and
  governed by `[sync].notify`. A probe (`dry_run`) answers without remembering the tip.
* ``stale_task``: the task-freshness paragraph (`services.freshness`) for the item the brief is
  about, governed by `[freshness].warn_commits` as at claim; it names the three ways to settle it.

Both inform and never raise: a git failure is no drift (not knowing is not drift).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...infra import worktree as W
from ...services import drift_notice as DN
from ...services import freshness as FR

_SOFT = (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError)


def moved(repo: Path, cfg: Any, st: Any, item: str, *, dry_run: bool = False) -> str:
    """The "main moved" line for ``item``'s own worktree, "" when none is due or it has none."""
    it = st.items.get(item) if item else None
    lease = it.lease if it is not None else None
    if lease is None or not lease.worktree or it.removed:
        return ""
    try:
        return DN.line(
            repo, W.load_path(repo, lease.worktree), "brief", cfg=cfg, item_globs=list(it.globs),
            once=not dry_run,
        )  # fmt: skip
    except _SOFT:
        return ""


def stale_task(repo: Path, cfg: Any, st: Any, events: Any, item: str) -> str:
    """The freshness paragraph of ``item`` when it drifted past `[freshness].warn_commits`."""
    it = st.items.get(item) if item else None
    knobs = cfg.freshness
    if (
        it is None
        or it.removed
        or it.state == "done"
        or not (knobs.warn_commits or knobs.block_commits)
    ):
        return ""
    try:
        f = FR.measure(repo, st, events, item, cfg=cfg)
    except _SOFT:
        return ""
    if f is None:
        return ""
    return FR.text_of(f, warn=knobs.warn_commits, block=knobs.block_commits)[1]


def block(repo: Path, cfg: Any, st: Any, events: Any, item: str, *, dry_run: bool = False) -> str:
    """Both lines, one per row, with the blank line that separates them from the brief ("" when
    neither is due)."""
    lines = [
        n
        for n in (
            moved(repo, cfg, st, item, dry_run=dry_run),
            stale_task(repo, cfg, st, events, item),
        )
        if n
    ]
    return "\n".join(lines) + "\n\n" if lines else ""
