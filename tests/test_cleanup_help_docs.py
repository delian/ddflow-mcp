"""DG-cleanup-help-dispose: `ddflow cleanup --help` names every class it reports, what --apply
does and refuses, and the route for a dirty tree; the guide carries the same table. The route
is ddflow's own `--force` since CLN-force-any-worktree: no git command, no lifted hook."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

ROOT = Path(__file__).resolve().parents[1]
CLASSES = (
    "merged",
    "unmerged",
    "dirty",
    "unreadable",
    "held",
    "adopted",
    "stranded",
    "scratch",
    "orphan",
    "stale_branch",
)


def test_the_cleanup_help_names_every_class_and_what_apply_does(repo):
    code, out, err = run_cli(repo, "cleanup", "--help")
    text = " ".join((out + err).split())
    assert code == 0
    for kind in CLASSES:
        assert kind in text, kind
    assert "--apply" in text
    assert "never touches a dirty tree" in text
    assert "ddflow cleanup --item <id> --force" in text
    assert ".ddflow/local/salvage/" in text
    assert "docs/guide/parallelism.md" in text


def test_the_guide_has_the_cleanup_table_and_the_forced_route():
    text = " ".join((ROOT / "docs" / "guide" / "parallelism.md").read_text("utf-8").split())
    assert "What `ddflow cleanup` reports and does" in text
    for kind in CLASSES:
        assert f"`{kind}`" in text, kind
    assert "ddflow cleanup --item P1.T4 --force" in text
    assert "`tree/`" in text and "`gitdir/`" in text and "salvage_keep_days" in text
