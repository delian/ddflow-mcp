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
from test_verify_shas import _repo_with_rewrite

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


def test_complete_without_sha_preserves_an_unavailable_recorded_landing(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "note", "--globs", "docs/**")
    landing = "deadbeef" * 5
    EventLog(repo, "legacy").append(
        "worktree.merged", "T1", {"sha": landing, "landed_after": landing}
    )
    pass_pipeline(repo, "T1", omit=("merge",))
    run_cli(
        repo,
        "gate",
        "record",
        "T1",
        "merge",
        "--outcome",
        "passed",
        "--evidence",
        "legacy merge event",
    )

    code, out, err = run_cli(repo, "complete", "T1", "--model", "claude-sonnet-5-5", agent="a1")

    assert code == 0, out + err
    assert fold(EventLog(repo).read_all(), strict=False).items["T1"].merged_sha == landing


def test_landed_after_is_an_accepted_landing_spelling(repo):
    landing = _git(repo, "rev-parse", "HEAD")
    item = SimpleNamespace(merged_sha="", landed_after=landing)

    assert finish._validated_completion_sha(repo, item, landing[:12]) == (landing, "", "")


def test_an_on_base_patch_equivalent_of_the_landing_is_accepted(repo):
    old, twin = _repo_with_rewrite(repo)
    item = SimpleNamespace(id="T1", base="main", merged_sha=old, landed_after="")

    assert finish._validated_completion_sha(repo, item, twin) == (twin, "", "")


def test_an_unavailable_recorded_landing_warns_without_a_vacuous_match(repo):
    other = _git(repo, "rev-parse", "HEAD")
    item = SimpleNamespace(id="T1", base="main", merged_sha="deadbeef" * 5, landed_after="")

    resolved, error, warning = finish._validated_completion_sha(repo, item, other)
    assert resolved == other and not error
    assert "does not match" in warning
    assert "ddflow correct T1 --field sha" in warning


def test_a_non_commit_object_is_not_an_explicit_completion_sha(repo):
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    item = SimpleNamespace(merged_sha="", landed_after="")

    resolved, error, warning = finish._validated_completion_sha(repo, item, tree)
    assert not resolved and not warning and "names no commit" in error


def test_complete_warns_on_a_real_non_landing_and_allows_immediate_correction(repo):
    merged = _merged(repo)
    _git(repo, "commit", "--allow-empty", "-qm", "unrelated later commit")
    unrelated = _git(repo, "rev-parse", "HEAD")

    code, out, err = run_cli(
        repo,
        "complete",
        "T1",
        "--sha",
        unrelated,
        "--model",
        "claude-sonnet-5-5",
        agent="a1",
    )

    assert code == 0, out + err
    assert "does not match" in err
    assert "ddflow correct T1 --field sha" in err
    assert fold(EventLog(repo).read_all(), strict=False).items["T1"].state == "done"
    assert LG.build(EventLog(repo).read_all(), "T1")["sha"] == unrelated

    code, out, err = run_cli(
        repo,
        "correct",
        "T1",
        "--field",
        "sha",
        "--text",
        merged,
        "--reason",
        "wrong explicit completion commit",
    )
    assert code == 0, out + err
    assert fold(EventLog(repo).read_all(), strict=False).items["T1"].merged_sha == merged
    assert LG.build(EventLog(repo).read_all(), "T1")["sha"] == merged
