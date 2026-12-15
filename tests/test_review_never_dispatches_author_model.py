"""The author's own model is never dispatched as a reviewer nor named as the passing one
(bug B6bb635dc70, D-reviewer-independence-soft): a different model of the same family
is accepted as tier `model`, the author's own weights never are."""

from __future__ import annotations

import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git

import ddflow.api.review as api
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import sessions as S

AUTHOR = "moonshotai/Kimi-K3.1-Pro"
SIBLING = "moonshotai/Kimi-K2.5"
OTHER = "deepseek-ai/DeepSeek-V4.1-Flash"


def _reviewer(path: Path) -> str:
    """A command reviewer that leaves a marker next to itself when it is called."""
    path.write_text(f"#!/bin/sh\ncat > /dev/null\ntouch '{path}.ran'\necho 'STATUS: NO FINDINGS'\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def _setup(repo: Path, tmp_path: Path, panel: list[tuple[str, str, str]]) -> None:
    """panel: (name, model, family). The author declared AUTHOR at `session start`."""
    run_cli(repo, "init")
    toml = "[worktree]\nenabled = false\n[review]\nenough_reviews = 0\n"
    for name, model, family in panel:
        cmd = _reviewer(tmp_path / name)
        toml += (
            f'[[reviewer]]\nname = "{name}"\nkind = "command"\ncommand = "{cmd}"\n'
            f'model = "{model}"\nfamily = "{family}"\ngates = ["critic"]\n'
        )
    (repo / ".ddflow" / "config.toml").write_text(toml)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "add files", "--globs", "*.py")
    _git(repo, "checkout", "-q", "-b", "feat")
    (repo / "x.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work")
    cfg = Config.load(repo, env={})
    cfg.agent.family = ""
    S.start(EventLog(repo, "author"), cfg, model=AUTHOR)


def _ran(tmp_path: Path, name: str) -> bool:
    return (tmp_path / f"{name}.ran").exists()


def _gate(repo: Path):
    return fold(EventLog(repo).read_all(), strict=False).items["T1"].gates.get("critic")


def test_the_authors_own_model_alone_is_unavailable_not_passed(repo, tmp_path):
    _setup(repo, tmp_path, [("own", AUTHOR, "moonshot")])
    out = api.review(repo, gate="critic", item="T1", branch="feat", agent="author")
    assert not _ran(tmp_path, "own")
    assert out.exit != 0
    gate = _gate(repo)
    assert gate is None or gate.outcome != "passed"


def test_the_authors_own_model_is_not_called_beside_an_outside_reviewer(repo, tmp_path):
    _setup(repo, tmp_path, [("own", AUTHOR, "moonshot"), ("cross", OTHER, "deepseek")])
    out = api.review(repo, gate="critic", item="T1", branch="feat", agent="author")
    assert out.exit == 0, out.reason
    assert not _ran(tmp_path, "own") and _ran(tmp_path, "cross")
    assert _gate(repo).evidence["reviewer"] == "cross"


def test_a_sibling_model_of_the_authors_family_still_reviews_as_tier_model(repo, tmp_path):
    _setup(repo, tmp_path, [("own", AUTHOR, "moonshot"), ("sib", SIBLING, "moonshot")])
    out = api.review(repo, gate="critic", item="T1", branch="feat", agent="author")
    assert out.exit == 0, out.reason
    assert not _ran(tmp_path, "own") and _ran(tmp_path, "sib")
    ev = _gate(repo).evidence
    assert ev["reviewer"] == "sib" and ev.get("independence_tier") == "model", ev


def test_the_identifying_reviewer_prefers_a_sibling_over_an_unrecognised_model(repo, tmp_path):
    from types import SimpleNamespace as NS

    from ddflow.api.review.run_reviewers import _identifying_reviewer, _without_author_model
    from ddflow.services.review.model import REVIEWED

    cfg = Config.load(repo, env={})
    mk = lambda n, m, f: NS(reviewer=n, model=m, family=f, status=REVIEWED, findings=[])  # noqa: E731
    results = [mk("unk", "mystery-model-x", ""), mk("sib", SIBLING, "moonshot")]
    assert _identifying_reviewer(results, AUTHOR, cfg).reviewer == "sib"
    own = [mk("own", AUTHOR, "moonshot"), mk("sib", SIBLING, "moonshot")]
    assert _identifying_reviewer(own, AUTHOR, cfg).reviewer == "sib"  # even unfiltered
    kept = _without_author_model(own, AUTHOR, cfg)
    assert _identifying_reviewer(kept, AUTHOR, cfg).reviewer == "sib"
    # only the author's own result left: nothing may name the pass
    assert _without_author_model(own[:1], AUTHOR, cfg) == []
