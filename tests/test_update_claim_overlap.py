"""B8111d43eea: `update --globs` judges a lease overlap exactly as `claim` does.

`claim` refuses any file another live lease covers (decision D-lease-overlap-only-by-break:
a plain claim of overlapping files is always refused with the holder named). `update` on a
claimed item re-judged the pair by the files the holder had actually CHANGED, so a file under
a wildcard lease (`docs/**`) the holder had not touched was refused at claim and accepted by
update, and an agent widened its lease past the refusal. The two paths share one rule now.
"""

from __future__ import annotations

from conftest import run_cli

from ddflow.api import items as AI
from ddflow.api import lifecycle as A
from ddflow.services import leases as L

HOLDER, ME, THIRD = "agent-holder", "agent-me", "agent-third"
FILE = "docs/guide/x.md"


def _setup(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "H1", "--title", "H1 fixture", "--globs", "docs/**")
    run_cli(repo, "task", "add", "M1", "--title", "M1 fixture", "--globs", "mine.py")
    run_cli(repo, "task", "add", "C1", "--title", "C1 fixture", "--globs", FILE)
    assert A.claim(repo, "H1", no_worktree=True, agent=HOLDER).ok
    assert A.claim(repo, "M1", no_worktree=True, agent=ME).ok


def test_update_refuses_the_file_claim_refuses_even_when_the_holder_never_changed_it(
    repo, monkeypatch
):
    _setup(repo)
    # the holder changed one doc and never touched FILE: the old update path called that free
    monkeypatch.setattr(L, "holder_changed_paths", lambda log, item: ["docs/other.md"])
    claimed = A.claim(repo, "C1", no_worktree=True, agent=THIRD)
    assert not claimed.ok and "docs/**" in claimed.reason, claimed.reason
    widened = AI.update(repo, "M1", AI.ItemEdit(globs=["mine.py", FILE]), agent=ME)
    assert not widened.ok, "update accepted a file that claim refuses"
    assert "docs/**" in widened.reason and HOLDER in widened.reason, widened.reason


def test_add_globs_of_the_same_file_is_refused_too_and_the_lease_stays_as_it_was(repo, monkeypatch):
    _setup(repo)
    monkeypatch.setattr(L, "holder_changed_paths", lambda log, item: [])
    code, out, err = run_cli(repo, "update", "M1", "--add-globs", FILE, agent=ME)
    assert code != 0 and "docs/**" in out + err, (out, err)
    from helpers import items_of

    assert items_of(repo)["M1"].lease.globs == ["mine.py"]
