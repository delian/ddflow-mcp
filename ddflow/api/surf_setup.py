"""What the setup, review, operations and CI commands (`surfaces/commands/`) read from the
domain layers: one forward each, no logic of their own. A command module prints and sets an
exit code; where a fact comes from is asked here, so a surface never imports a service or
the infra layer directly (the `surfaces-through-api` contract)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters.env import DEFAULT as ENV
from ..core.model import State
from ..infra import worktree as W
from ..services import gates as G
from ..services import importer as IM
from ..services import review as R
from ..services import reviewer_trust as RT
from ..services.adopt import rules_status
from ..services.tree_owner import foreign_tree_owner

REVIEWED = R.REVIEWED
ReviewerRefused = RT.ReviewerRefused
IMPORT_KINDS = IM.KINDS


def tree_is_dirty(tree: Path, rel: str) -> bool:
    """Whether ``rel`` under ``tree`` shows in `git status`; an unreadable status counts."""
    return W.status(tree, rel) != []


def _same_repo(here: Path, repo: Path) -> bool:
    """Whether ``here`` is a tree of the clone ``repo`` belongs to."""
    common = [
        W.git(p, "rev-parse", "--path-format=absolute", "--git-common-dir") for p in (here, repo)
    ]
    return (
        all(r.ok for r in common) and Path(common[0].out).resolve() == Path(common[1].out).resolve()
    )


def head_here_or_repo(repo: Path, where: Path | None = None) -> str:
    """HEAD of ``where`` (default: the current directory) when it is a worktree of THIS
    repository, else the repository's HEAD."""
    here = where if where is not None else Path.cwd()
    return (W.rev(here, "HEAD") or "HEAD") if _same_repo(here, repo) else "HEAD"


def caller_tree(repo: Path, called_from: Path, foreign: bool, agent: str, events: Any) -> Path:
    """The tree a command's default ref is read from: ``called_from`` when it is a linked
    worktree or another identity's tree was swapped for the primary (``foreign``); else the
    shell's directory when that is a tree of ``repo`` and the caller's own (an explicit
    --repo makes ``called_from`` the primary, whatever the shell stands in).

    A gate's command takes the tree the gate started it in, whoever made that tree: swapping
    it for the primary tested main and recorded the branch passed (Bci-tested-base)."""
    in_gate = ENV.get("DDFLOW_RUNNING_GATE") and W.current(called_from) is None
    if in_gate and _same_repo(Path.cwd(), repo):
        return Path.cwd()
    if foreign or W.current(called_from) is not None:
        return called_from
    here = Path.cwd()
    if not _same_repo(here, repo):
        return called_from
    return called_from if foreign_tree_owner(repo, here, agent, events) else here


def rules_needing_attention(tree: Path) -> list[Any]:
    """The project-rules surface findings that want an operator's eye."""
    return [r for r in rules_status(tree) if r.needs_attention]


def approve_gate(*args: Any, **kwargs: Any) -> str:
    """`gates.approve`: the human checkpoint of a gate (`ddflow approve`)."""
    return G.approve(*args, **kwargs)


def reviewer_presets() -> dict[str, dict[str, Any]]:
    return R.PRESETS


def reviewers_named(repo: Path, name: str) -> list[Any]:
    """The configured reviewers, or just the one called ``name``."""
    return [r for r in R.load_reviewers(repo) if not name or r.name == name]


def probe_reviewer(
    reviewer: Any, diff: str, intent: str, *, repo: Path | None = None
) -> tuple[Any, Any]:
    """`ddflow reviewers test`: (the review of a canned diff, the reading probe made before it --
    None when the reviewer could not even be asked)."""
    probes: list[Any] = []
    res = R.review(reviewer, diff, intent=intent, repo=repo, read_probe=probes.append)
    return res, probes[-1] if probes else None


def reviewer_agent_marker(agent: str) -> str:
    """Why this identity is an agent's ("" for a person): a command reviewer needs a person."""
    return RT.agent_marker(agent)


def reviewers_pending(repo: Path, state: State) -> list[dict[str, Any]]:
    return RT.pending(repo, state)


def approve_reviewer(
    repo: Path, name: str, *, requested_agent: str, note: str, approval: str = ""
) -> str:
    return RT.approve(repo, name, requested_agent=requested_agent, note=note, approval=approval)
