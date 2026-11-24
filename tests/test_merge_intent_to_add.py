"""`merge` into a primary that holds intent-to-add entries (B79ad221d27).

`git add -N <untracked file>` leaves an index entry with no content. With uncommitted tracked
work beside it, `git merge` (a real merge) first saves the dirty tree and dies with
`error: Entry '<file>' not uptodate ... fatal: stash failed`, merging nothing: another agent's
`git add -N` in the shared primary blocked every landing, and retrying never helped. The merge
now sets the entries aside for the attempt and puts them back, so the file stays what it was
(intent-to-add, content untouched) and the branch lands.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_flow import _commit, _git

from ddflow.config import Config
from ddflow.infra import worktree as W


def _setup(repo):
    cfg = Config()
    wt = W.create(repo, cfg, "T1")
    _commit(wt.path, "f.py", "x\n", "feat: f")
    _commit(repo, "g.py", "y\n", "main moves")  # a real merge, not a fast-forward
    (repo / "README.md").write_text("dirty tracked\n")  # makes git save state
    (repo / "scratch.txt").write_text("someone else's draft\n")
    _git(repo, "add", "-N", "scratch.txt")  # another agent's intent-to-add entry
    return cfg, wt


def test_a_merge_lands_beside_an_intent_to_add_entry_and_keeps_it(repo):
    cfg, wt = _setup(repo)
    r = W.merge(repo, cfg, wt)
    assert r.ok, r.err or r.out
    assert _git(repo, "show", "HEAD:f.py") == "x"
    assert (repo / "README.md").read_text() == "dirty tracked\n"
    assert (repo / "scratch.txt").read_text() == "someone else's draft\n"
    # still intent-to-add: `git diff` lists it as a new file, the index holds the empty blob
    assert _git(repo, "diff", "--name-only", "--diff-filter=A") == "scratch.txt"


def test_a_clean_tree_with_an_intent_to_add_entry_still_merges(repo):
    cfg = Config()
    wt = W.create(repo, cfg, "T1")
    _commit(wt.path, "f.py", "x\n", "feat: f")
    _commit(repo, "g.py", "y\n", "main moves")
    (repo / "keep.txt").write_text("draft\n")
    _git(repo, "add", "-N", "keep.txt")
    r = W.merge(repo, cfg, wt)
    assert r.ok, r.err or r.out
    assert _git(repo, "diff", "--name-only", "--diff-filter=A") == "keep.txt"
