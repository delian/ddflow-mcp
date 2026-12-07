"""B-spawn-supervise-needs-world: supervised launches use scheduler dependency verdicts."""

from __future__ import annotations

from pathlib import Path

from conftest import run_cli

from ddflow.api import spawn_supervise as S
from ddflow.api._base import _load
from ddflow.infra.log import EventLog
from ddflow.services.swarm.score import Item, Lane, refusals
from ddflow.services.swarm.score_config import Weights


def _project(repo: Path, *, complete_dependency: bool) -> None:
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "dep", "--title", "dependency")
    run_cli(repo, "task", "add", "target", "--title", "target", "--needs", "dep")
    if complete_dependency:
        EventLog(repo, "worker").append("item.completed", "dep", {"sha": "abc123"})


def _world(repo: Path):
    _log, cfg, st = _load(repo, "test-supervisor")
    return S._world(repo, "target-lane", st, {}, cfg)


def _refusals(world) -> list[str]:
    item = Item("target", needs=("dep",))
    lane = Lane("target-lane", "test-family", "test-model")
    return refusals(item, lane, world, Weights())


def test_completed_dependency_satisfies_supervised_launch_needs(repo: Path):
    """A completion event folded by _load must satisfy the same need at supervised launch."""
    _project(repo, complete_dependency=True)

    world = _world(repo)

    assert world.done == frozenset({"dep"})
    assert _refusals(world) == []


def test_open_dependency_remains_refused_for_supervised_launch(repo: Path):
    _project(repo, complete_dependency=False)

    world = _world(repo)

    assert world.done == frozenset()
    assert _refusals(world) == ["open needs: dep"]
