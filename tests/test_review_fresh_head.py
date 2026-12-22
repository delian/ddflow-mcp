"""Bbf899e9183: a reader that compares ``HEAD`` (not the landed commit) after a landing needs no
clean-merge check, since a resolution committed there is in the history it reads."""

from __future__ import annotations

from dataclasses import replace

import pytest
from test_review_fresh_readers import _shared
from test_stop_protocol import _git, _item

from ddflow.config import Config
from ddflow.services.completion import review_fresh as RF
from ddflow.services.gates.stale_why import StaleNote


def test_a_resolution_under_head_is_not_taken_for_a_sync(repo):
    tree = _shared(repo)
    head = _git(tree, "rev-parse", "HEAD")
    (repo / "pins.txt").write_text("one\n\n\n\n\n\nlast\ntheirs\n")
    _git(repo, "commit", "-qam", "main edits the same line")
    before = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(Exception, match="merge"):
        _git(repo, "merge", "-q", "--no-ff", "--no-edit", head)
    (repo / "pins.txt").write_text("one\n\n\n\n\n\nlast\nresolved by hand\n")
    _git(repo, "add", "pins.txt")
    _git(repo, "commit", "-qm", "land, conflict resolved")
    it = replace(
        _item(repo),
        merged_sha=_git(repo, "rev-parse", "HEAD"),
        merged_head=head,
        landed_before=before,
    )
    notes = RF.refine_item_notes(
        repo, Config.load(repo), it, repo, "HEAD", ["a.py", "pins.txt"], [StaleNote("critic", "")]
    )
    assert [n.gate for n in notes if n.gate == "critic" and "pins.txt" in n.why] == ["critic"]
