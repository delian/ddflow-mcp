"""Regression for B1d0b9c62f6: a lane tree must not introduce a third agent identity."""

from __future__ import annotations

from pathlib import Path

from ddflow.config import Config
from ddflow.infra.log import EventLog, default_agent_id
from ddflow.services import identity as ID
from ddflow.services import leases as L


def _collision(repo: Path, cfg: Config) -> tuple[Path, Path]:
    log = EventLog(repo, "fixture")
    log.append("phase.added", "P", {"title": "Identity fixtures"})
    trees: list[Path] = []
    for index, name in enumerate(("first-tree", "second-tree"), start=1):
        item = f"T{index}"
        tree = repo.parent / name
        tree.mkdir()
        trees.append(tree)
        log.append("task.added", item, {"parent": "P", "title": item})
        L.acquire(
            log,
            cfg,
            item,
            holder="implementer",
            worktree=str(tree),
            branch=f"ddflow/{item}",
            globs=[f"src/{name}.py"],
        )
    return trees[0], trees[1]


def test_each_tree_derives_its_claim_holder_even_when_two_lanes_share_a_name(repo):
    """Two explicit `implementer` claims share one name; their trees must not derive two more.

    Before B1d0b9c62f6 was fixed, resolving inside either tree ignored its live lease and
    produced a host/tree/clone id instead. Hook tools then looked outside `implementer`'s
    leases and refused the caller with "no live lease".
    """
    cfg = Config.load(repo)
    first, second = _collision(repo, cfg)

    first_id = ID.resolve(first, cfg)
    second_id = ID.resolve(second, cfg)

    assert first_id.id == second_id.id == "implementer"
    assert first_id.source == second_id.source == "tree"


def test_tree_resolution_keeps_the_optional_config_fallback(repo):
    """B1d0b9c62f6 review: a missing lease/log section must not crash resolution."""
    cfg = Config.load(repo)
    first, _second = _collision(repo, cfg)
    cfg.lease = None
    cfg.log = None

    assert ID.resolve(first, cfg).id == "implementer"


def test_tree_resolution_does_not_leak_another_holder_or_rename_an_unrelated_tree(repo):
    """The match is the exact tree, never the project's first live holder."""
    cfg = Config.load(repo)
    _collision(repo, cfg)
    other = repo.parent / "other-holder-tree"
    other.mkdir()
    log = EventLog(repo, "fixture")
    log.append("task.added", "T3", {"parent": "P", "title": "Another holder"})
    L.acquire(
        log,
        cfg,
        "T3",
        holder="other-implementer",
        worktree=str(other),
        branch="ddflow/T3",
        globs=["src/other.py"],
    )
    unrelated = repo.parent / "unrelated-tree"
    unrelated.mkdir()

    assert ID.resolve(other, cfg) == ID.AgentId("other-implementer", "tree")
    assert ID.resolve(unrelated, cfg) == ID.AgentId(default_agent_id(unrelated), "derived")
