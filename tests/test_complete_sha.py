"""B-complete-records-no-sha: `complete` fills the sha from the merge event, so a merged
item completes "as <merge sha>" and the ledger records that sha, never an empty one
(`show --report` reads an empty sha as "completed ... as -").

The fill is `finish.complete`'s ``sha = sha or it.merged_sha`` (B9f8019c521): without it a
merged item records an empty sha even though `merge` had recorded its landing.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from conftest import pass_pipeline, run_cli
from helpers import git as _git
from test_na_required_gate import _worktree_with_change

from ddflow.api.lifecycle.complete import finish
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import ledger as LG


def _merged(repo) -> str:
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "note", "--globs", "docs/**")
    _worktree_with_change(repo, "docs/note.md")
    pass_pipeline(repo, "T1", omit=("merge",))
    code, out, err = run_cli(repo, "merge", "T1", agent="a1")
    assert code == 0, out + err
    merged = fold(EventLog(repo).read_all(), strict=False).items["T1"].merged_sha
    assert merged, "the merge recorded no landing sha to complete with"
    return merged


def test_complete_of_a_merged_item_records_the_merge_sha(repo):
    _merged(repo)
    code, out, err = run_cli(repo, "complete", "T1", "--model", "claude-sonnet-5-5", agent="a1")
    assert code == 0, out + err

    st = fold(EventLog(repo).read_all(), strict=False)
    it = st.items["T1"]
    led = LG.build(EventLog(repo).read_all(), "T1")
    assert led["sha"] == it.merged_sha, (
        f"completed with no merge sha: {led['sha']!r} != {it.merged_sha!r}"
    )


def test_complete_accepts_an_abbreviated_recorded_landing(repo):
    merged = _merged(repo)

    code, out, err = run_cli(
        repo,
        "--json",
        "complete",
        "T1",
        "--sha",
        merged[:12],
        "--model",
        "claude-sonnet-5-5",
        agent="a1",
    )

    assert code == 0, out + err
    assert json.loads(out)["sha"] == merged


def test_landed_after_is_an_accepted_landing_spelling(repo):
    landing = _git(repo, "rev-parse", "HEAD")
    item = SimpleNamespace(merged_sha="", landed_after=landing)

    assert finish._validated_completion_sha(repo, item, landing[:12]) == (landing, "")


def test_a_non_commit_object_is_not_an_explicit_completion_sha(repo):
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    item = SimpleNamespace(merged_sha="", landed_after="")

    resolved, error = finish._validated_completion_sha(repo, item, tree)
    assert not resolved and "names no commit" in error


def test_complete_refuses_a_real_commit_that_is_not_the_landing(repo):
    _merged(repo)
    _git(repo, "commit", "--allow-empty", "-qm", "unrelated later commit")
    unrelated = _git(repo, "rev-parse", "HEAD")

    code, out, err = run_cli(
        repo,
        "complete",
        "T1",
        "--sha",
        unrelated,
        "--force",
        "--model",
        "claude-sonnet-5-5",
        agent="a1",
    )

    assert code == 3, out + err
    assert "not this item's landing" in err
    assert "ddflow correct T1 --field sha" in err
    assert fold(EventLog(repo).read_all(), strict=False).items["T1"].state != "done"
