"""The hand-off note of a paused documents-only item names the gates of ITS pipeline (Bab8e8521c4)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import gates as G
from ddflow.services.completion import changed_paths


def _paused(repo, path: str) -> tuple[dict, list[str]]:
    """(the note of a paused item that changed ``path``, the gates `show` says it still owes)."""
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "docs/**,src/**")
    code, out, err = run_cli(repo, "--json", "claim", "T1", agent="a1")
    assert code == 0, err
    file = Path(json.loads(out)["worktree"]) / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("words = 1\n")
    code, out, err = run_cli(
        repo, "gate", "record", "T1", "rules", "--outcome", "passed", "--evidence", "read",
        agent="a1",
    )  # fmt: skip
    assert code == 0, err
    code, out, err = run_cli(repo, "pause", "T1", "--note", "later", agent="a1")
    assert code == 0, out + err
    state, cfg = fold(EventLog(repo).read_all(), strict=False), Config.load(repo)
    it = state.items["T1"]
    own = G.status(
        state, cfg, "T1", G.load_gates(repo, cfg), diff=lambda: changed_paths(repo, it), repo=repo
    )
    row = json.loads(run_cli(repo, "show", "T1", "--compact", "--json")[1])
    shown = row["items"][0]["step"] if "items" in row else row["step"]
    still = [g for g in own.pipeline if g not in own.done and g not in own.not_applicable]
    assert still[0] == shown
    return it.paused, still


@pytest.mark.parametrize("path", ["docs/a.md", "src/a.py"])
def test_the_note_owes_what_show_says_the_item_owes(repo, path):
    note, still = _paused(repo, path)
    assert note["owed"] == still and still
    assert f"then the {still[0]} gate" in note["next"]
    assert ("research" in still) is (path == "src/a.py")
