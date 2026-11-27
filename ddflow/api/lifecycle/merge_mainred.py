"""What `merge` does about a red main (DX-main-red-state): the hold and the bug it files.

Part of `ddflow.api.lifecycle`; the state is `services/mainwatch.py`."""

from __future__ import annotations

from pathlib import Path

from ...core import outcome as O
from ...services import mainwatch as MW
from .._base import _load
from ..main_state import file_red


def _main_red_gate(repo: Path, cfg, st, item: str, say, agent: str = "") -> O.Outcome | None:
    """The refusal `[merge].when_main_red = hold` makes of a merge that does not fix a red main,
    else None (a warning goes to ``say``). Nobody forces past it: the way through is the red's
    fix task, or a person setting `[merge].when_main_red = warn`. A red only a remote run
    shows has no fix task until one is filed, so it is filed here, before the verdict."""
    if cfg.merge.when_main_red not in MW.WHEN_MAIN_RED:
        return None
    state = MW.current(repo, cfg, st)
    if state.red and state.evidence == "check" and file_red(repo, agent=agent)["bugs"]:
        _log, cfg, st = _load(repo, agent)
        state = MW.current(repo, cfg, st)
    refuse, warn = MW.merge_verdict(cfg, state, item)
    if warn and say:
        say(warn)
    return O.refused("worktree.merged", refuse, id=item, sha="", dirty=[]) if refuse else None


def _with_main_bug(ci_after: dict, repo: Path, cfg, agent: str) -> dict:
    """The post-merge check's answer plus the bug a red whole-suite record of main is owed:
    once while it is open, none when main is not red from a new failing id. Not asked when
    `[ci].on_merge` is off (the operator turned the post-merge watch off)."""
    if cfg.ci.on_merge == "off":
        return ci_after
    red = file_red(repo, agent=agent)
    if not red["bugs"]:
        return ci_after
    return {
        "status": "nothing to check",  # no CI command ran; the human view names the status
        **ci_after,
        "bugs": [*ci_after.get("bugs", []), *red["bugs"]],
        "fix_tasks": {**ci_after.get("fix_tasks", {}), **red["fix_tasks"]},
    }
