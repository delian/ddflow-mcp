"""What `merge` does about a red main (DX-main-red-state): the hold and the bug it files.

Part of `ddflow.api.lifecycle`; the state is `services/mainwatch.py`."""

from __future__ import annotations

from pathlib import Path

from ...core import globs as GL
from ...core import outcome as O
from ...services import changes as CH
from ...services import mainwatch as MW
from ..main_state import file_red


def _proven_unrelated(
    repo: Path, state: MW.MainState, it, target: str, source_branch: str
) -> bool | None:
    """Promiscuous merge evidence: True proven unrelated, False overlapping,
    None when changed paths or red test reach could not be proved."""
    if state.checks:
        return None
    red_tests = list(state.new)
    test_files: list[str] = []
    for test_id in red_tests:
        if "::" not in test_id:
            return None
        test_file = test_id.split("::", 1)[0]
        if not test_file.endswith(".py"):
            return None
        test_files.append(test_file)
    test_files = sorted(set(test_files))
    if not test_files or not source_branch:
        return None
    changed = CH.changed_paths(
        repo, target, tip=source_branch, include=("committed",), fork=True
    )
    if changed is None or not changed:
        return None
    globs = list(it.globs or ())
    for test_file in test_files:
        if any(path == test_file or GL.match(path, test_file) for path in changed):
            return False
        if any(GL.inside(test_file, glob) for glob in globs):
            return False
    def safe_doc(path: str) -> bool:
        return path.endswith((".md", ".mdx", ".rst", ".txt"))
    return True if all(safe_doc(path) for path in changed) else None


def _main_red_gate(
    repo: Path, cfg, st, item: str, target: str, it, source_branch: str, say
) -> O.Outcome | None:
    """The refusal `[merge].when_main_red = hold` makes of a merge that does not fix a red main,
    else None (a warning goes to ``say``). Nobody forces past it: the way through is the red's
    fix task, or a person setting `[merge].when_main_red = warn`."""
    if cfg.merge.when_main_red not in MW.WHEN_MAIN_RED:
        return None
    state = MW.current(repo, cfg, st, branch=target)
    unrelated = _proven_unrelated(repo, state, it, target, source_branch) if (
        cfg.merge.when_main_red == "promiscuous" and state.red
    ) else None
    refuse, warn = MW.merge_verdict(cfg, state, item, unrelated=unrelated)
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
