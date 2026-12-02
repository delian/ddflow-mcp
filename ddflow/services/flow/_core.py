"""PR flow: where an item lands, and how its worktree forks.

Part of the former ``ddflow/services/flow.py``, split into submodules that stay under
30k chars each (rule r-small-files); see the package docstring for the full story.
"""

from __future__ import annotations

from pathlib import Path

from ...config import Config
from ...core import flow as F
from ...core.model import REVIEW, Item, State, fold
from ...core.schedule import inherited_deps
from ...infra import worktree as W
from ...infra.log import EventLog


def _state(log: EventLog) -> State:
    return fold(log.read_all(), strict=False)


def _red_fix_base(st: State, it: Item, cfg: Config, line: str) -> str:
    """The known test base of a generated fix without an explicit flow target."""
    if len(it.fixes) != 1 or it.promote_to or F.is_maintenance(cfg, line):
        return ""
    bug = st.bugs.get(it.fixes[0])
    if bug is None or bug.fix_task != it.id:
        return ""
    return bug.test_base.removeprefix("refs/heads/")


def target(repo: Path, cfg: Config, it: Item, st: State) -> str:
    """Resolve the final branch, including a generated fix's recorded test base."""
    line = F.effective_line(st, it)
    return _red_fix_base(st, it, cfg, line) or F.target_branch(
        it, cfg, W.default_branch(repo), line
    )


def back_merge_targets(repo: Path, cfg: Config, it: Item, st: State, *, base: str) -> list[str]:
    """Keep GitFlow develop current with fixes that landed on production."""
    line = F.effective_line(st, it)
    default = W.default_branch(repo)
    if cfg.flow.model == F.GITFLOW and _red_fix_base(st, it, cfg, line):
        production = F.production(cfg, default).removeprefix("refs/heads/")
        develop = cfg.flow.develop_branch
        if base.removeprefix("refs/heads/") == production != develop.removeprefix("refs/heads/"):
            return [develop]
        return []
    return F.back_merge_targets(it, cfg, default, line)


def stacked_on(st: State, it: Item) -> Item | None:
    """The dependency whose unmerged branch ``it`` forked from, if it is still unmerged."""
    if not it.base:
        return None
    for other in st.items.values():
        if other.id != it.id and other.branch == it.base and other.state == REVIEW:
            return other
    return None


def fork_point(repo: Path, cfg: Config, st: State, it: Item) -> tuple[str, str]:
    """(base, branch) for a new worktree: stacked on a dependency, or off the target."""

    branch = F.branch_name(it, cfg)
    stack = F.stack_base(st, it, cfg, [d for _, d in inherited_deps(st, it, cfg)])
    if stack.base:
        return stack.base, branch
    base = target(repo, cfg, it, st)
    if cfg.flow.integration == "pr":
        # Fork from what the forge HAS, not from a local branch nobody pulls: in PR mode
        # every merge happens remotely, so the local base is stale by construction.
        remote = cfg.flow.remote
        if W.fetch(repo, remote, base).ok and W.rev(repo, f"{remote}/{base}"):
            return f"{remote}/{base}", branch
    return base, branch
