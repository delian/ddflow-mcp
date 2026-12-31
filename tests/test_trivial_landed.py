"""A landed change is never excused as "no behavior change" by comparing the wrong trees
(B42815fb116): once an item landed, the tree it is judged in is not its own branch."""

from __future__ import annotations

import pytest
from conftest import run_cli
from helpers import requires_no_check

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra import worktree as W
from ddflow.infra.log import EventLog
from ddflow.services import completion as CO
from ddflow.services import gates as G
from ddflow.services.docsonly import TRIVIAL_EXCUSED_GATES, diff_is_docs_only, diff_is_trivial

PATH = "src/mod.py"


def _git(tree, *args: str) -> None:
    got = W.git(tree, *args)
    assert got.ok, got.err


def _commit(tree, path: str, content: str) -> None:
    f = tree / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(content)
    _git(tree, "add", path)
    _git(tree, "commit", "-qm", f"change {path}")


def _state(repo):
    return fold(EventLog(repo).read_all())


def _claimed(repo, *flags: str):
    run_cli(repo, "init")
    requires_no_check(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _commit(repo, PATH, "x = 1\n")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/**")
    code, out, err = run_cli(repo, "claim", "T1", *flags, agent="a1")
    assert code == 0, out + err
    return _state(repo).items["T1"]


def _judged(repo) -> tuple[bool, bool, list[str]]:
    """(trivial, an independent reviewer is asked for, the pipeline) of T1 as `complete` sees it."""
    cfg = Config.load(repo)
    cfg.gates.task_pipeline = [*cfg.gates.task_pipeline, "ci"]
    state = _state(repo)
    it = state.items["T1"]
    paths = CO.changed_paths(repo, it)
    assert paths == [PATH]
    status = G.status(state, cfg, "T1", None, diff=lambda: paths, repo=repo)
    return (
        diff_is_trivial(it, cfg, repo, paths),
        CO.needs_independent_reviewer(it, cfg, paths, repo),
        status.pipeline,
    )


def _assert_reviewed(repo) -> None:
    trivial, reviewer, pipeline = _judged(repo)
    assert not trivial
    assert reviewer
    assert set(TRIVIAL_EXCUSED_GATES) <= set(pipeline), pipeline


@pytest.mark.parametrize("keep", [(), ("--keep",)], ids=["tree-removed", "tree-kept"])
def test_a_landed_logic_change_keeps_its_review_whatever_branch_is_checked_out(repo, keep):
    """The primary checkout on a side branch that holds the landing (or the kept worktree, whose
    base moved past it) shows no difference from the base for the item's files."""
    it = _claimed(repo)
    _commit(W.load_path(repo, it.worktree), PATH, "x = 2\n")
    code, out, err = run_cli(repo, "merge", "T1", *keep, agent="a1")
    assert code == 0, out + err
    _git(repo, "checkout", "-qb", "other")
    _git(repo, "add", "-A")
    _commit(repo, "unrelated.txt", "u\n")

    assert _state(repo).items["T1"].landed_after
    _assert_reviewed(repo)


@pytest.mark.parametrize("how", [("merge", "-q", "--no-ff", "-m", "land"), ("cherry-pick",)])
def test_a_kept_worktree_landed_by_plain_git_keeps_its_review(repo, how):
    """No landing is recorded and the worktree is the item's own, but the base holds the same
    change, under the same commit or another one."""
    it = _claimed(repo)
    _commit(W.load_path(repo, it.worktree), PATH, "x = 2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "records", "--allow-empty")
    _git(repo, *how, it.branch)
    _git(repo, "add", "-A")
    _commit(repo, "unrelated.txt", "u\n")

    it = _state(repo).items["T1"]
    assert not it.landed_after and it.worktree
    cfg = Config.load(repo)
    assert not diff_is_trivial(it, cfg, repo, [PATH])
    assert CO.needs_independent_reviewer(it, cfg, [PATH], repo)


@pytest.mark.parametrize("ff", ["--no-ff", "--ff-only"])
def test_a_comment_after_an_unrecorded_landing_does_not_excuse_the_landed_logic(repo, ff):
    """The logic went to the base by a plain merge; the kept worktree then gets a comment. What is
    left of the branch is only a comment, but the item is not."""
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    _commit(tree, PATH, "x = 2\n")
    _git(repo, "merge", "-q", ff, it.branch)
    _commit(tree, PATH, "x = 2  # two\n")
    it = _state(repo).items["T1"]
    assert it.base_sha and not it.landed_after
    assert not diff_is_trivial(it, Config.load(repo), repo, [PATH])


def test_logic_that_came_in_through_a_side_branch_keeps_its_review(repo):
    """The side branch is merged into the item's branch and, by plain git, into the base as well:
    the base and the branch then agree on the file, and no commit of the branch itself shows it."""
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    _git(repo, "branch", "side", it.base_sha)
    side = repo.parent / "side"
    _git(repo, "worktree", "add", "-q", str(side), "side")
    _commit(side, PATH, "x = 2\n")
    _git(tree, "merge", "-q", "--no-ff", "--no-edit", "side")
    _git(repo, "merge", "-q", "--no-ff", "--no-edit", "side")
    assert not diff_is_trivial(_state(repo).items["T1"], Config.load(repo), repo, [PATH])


def test_a_change_judged_after_the_base_was_rewritten_keeps_its_review(repo):
    """The item turns 2 back into 1. The rewritten base shares only the older commit that also has
    1, so from there the change looks like none."""
    run_cli(repo, "init")
    requires_no_check(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _commit(repo, PATH, "x = 1\n")
    old = W.rev(repo, "HEAD")
    _commit(repo, PATH, "x = 2\n")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    it = _state(repo).items["T1"]
    _commit(W.load_path(repo, it.worktree), PATH, "x = 1\n")
    _git(repo, "checkout", "-qB", W.default_branch(repo), old, "--force")
    _commit(repo, PATH, "x = 3\n")
    assert not diff_is_trivial(it, Config.load(repo), repo, [PATH])


def test_an_item_whose_start_is_not_on_record_keeps_its_review(repo):
    """An adopted or imported tree: nothing tells whether part of its work landed already."""
    it = _claimed(repo)
    _commit(W.load_path(repo, it.worktree), PATH, "x = 1  # one\n")
    assert diff_is_trivial(it, Config.load(repo), repo, [PATH])
    it.base_sha = ""
    assert not diff_is_trivial(it, Config.load(repo), repo, [PATH])


def test_a_comment_only_change_stays_trivial_after_a_sync(repo):
    """Merging the base into the branch lands nothing: the change is still only a comment."""
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    _commit(tree, PATH, "x = 1  # one\n")
    _git(repo, "add", "-A")
    _commit(repo, "unrelated.txt", "u\n")
    _git(tree, "merge", "-q", "--no-edit", W.default_branch(repo))
    assert diff_is_trivial(it, Config.load(repo), repo, [PATH])


def test_a_change_committed_without_a_worktree_keeps_its_review(repo):
    """Work committed straight to the base records no landing, so only the checked-out branch
    tells that the tree is not the item's own."""
    _claimed(repo, "--no-worktree")
    _commit(repo, PATH, "x = 2\n")
    _git(repo, "commit", "--amend", "-qm", "T1: change")
    _git(repo, "checkout", "-qb", "other")
    _git(repo, "add", "-A")
    _commit(repo, "unrelated.txt", "u\n")

    it = _state(repo).items["T1"]
    assert not it.landed_after and not it.worktree
    assert not diff_is_trivial(it, Config.load(repo), repo, [PATH])


def test_a_format_only_change_on_the_items_own_branch_is_still_trivial(repo):
    """Work without a worktree, judged on the branch the item recorded, is the item's own."""
    _git(repo, "checkout", "-qb", "feat")
    it = _claimed(repo, "--no-worktree")
    it.branch, it.base = "feat", W.default_branch(repo)
    it.base_sha = W.rev(repo, "HEAD")
    _git(repo, "branch", "-f", it.base, "HEAD")
    _commit(repo, PATH, "x  =  1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "records", "--allow-empty")
    assert diff_is_trivial(it, Config.load(repo), repo, [PATH])


# -- the excuse holds after the merge, for exactly what landed (Bd277483c2f, Q01ea505abb) --------


def _merge(repo, *flags: str):
    code, out, err = run_cli(repo, "merge", "T1", *flags, agent="a1")
    assert code == 0, out + err
    it = _state(repo).items["T1"]
    assert it.landed_after and it.merged_head
    return it


@pytest.mark.parametrize("keep", [(), ("--keep",)], ids=["tree-removed", "tree-kept"])
@pytest.mark.parametrize("synced", [False, True])
def test_a_landed_format_only_change_keeps_its_excuse(repo, keep, synced):
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    _commit(tree, PATH, "x  =  1  # one\n")
    if synced:
        _git(repo, "add", "-A")
        _commit(repo, "unrelated.txt", "u\n")
        _git(tree, "merge", "-q", "--no-edit", W.default_branch(repo))
    assert _judged(repo)[0]
    _merge(repo, *keep)
    (repo / "scratch.py").write_text("somebody else's uncommitted file\n")
    _commit(repo, "later.py", "y = 1\n")
    trivial, reviewer, pipeline = _judged(repo)
    assert trivial and not reviewer
    assert not set(TRIVIAL_EXCUSED_GATES) & set(pipeline), pipeline


def test_a_comment_landed_after_its_logic_went_in_by_plain_git_keeps_its_review(repo):
    """The landed range shows only the comment; the branch that landed holds the logic too."""
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    _commit(tree, PATH, "x = 2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "records", "--allow-empty")
    _git(repo, "merge", "-q", "--no-ff", "--no-edit", it.branch)
    _commit(tree, PATH, "x = 2  # two\n")
    _merge(repo)
    _assert_reviewed(repo)


def test_logic_that_both_sides_wrote_keeps_its_review(repo):
    """The base got the same line from someone else, so the landing adds only the comment to it;
    on the item's branch the line is its own."""
    run_cli(repo, "init")
    requires_no_check(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    pad = "".join(f"a{n} = {n}\n" for n in range(9))
    _commit(repo, PATH, f"x = 1\n{pad}")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/**")
    assert run_cli(repo, "claim", "T1", agent="a1")[0] == 0
    it = _state(repo).items["T1"]
    _commit(W.load_path(repo, it.worktree), PATH, f"x = 2\n{pad}# end\n")
    _git(repo, "add", "-A")
    _commit(repo, PATH, f"x = 2\n{pad}")
    it = _merge(repo)
    shown = W.git(repo, "diff", it.landed_before, it.landed_after, "--", PATH).out
    assert "+# end" in shown and "x = 2" not in [
        ln[1:] for ln in shown.splitlines() if ln[0] in "+-"
    ]
    _assert_reviewed(repo)


def test_a_landing_that_changed_more_than_the_branch_keeps_its_review(repo):
    """What was added while merging is judged too."""
    it = _claimed(repo)
    _commit(W.load_path(repo, it.worktree), PATH, "x = 1  # one\n")
    it = _merge(repo)
    _commit(repo, PATH, "x = 3  # one\n")
    it.landed_after = it.merged_sha = W.rev(repo, "HEAD")
    assert not diff_is_trivial(it, Config.load(repo), repo, [PATH])


def test_a_landing_recorded_by_hand_keeps_its_review(repo):
    """No merge of ddflow's vouches for which commits are the item's."""
    it = _claimed(repo)
    _commit(W.load_path(repo, it.worktree), PATH, "x = 1  # one\n")
    it = _merge(repo)
    cfg = Config.load(repo)
    assert diff_is_trivial(it, cfg, repo, [PATH])
    head, it.merged_head = it.merged_head, ""
    assert not diff_is_trivial(it, cfg, repo, [PATH])
    it.merged_head, it.landed_paths = head, ["src/**"]
    assert not diff_is_trivial(it, cfg, repo, [PATH])
    it.landed_paths, it.landed_before = [], "0" * 40
    assert not diff_is_trivial(it, cfg, repo, [PATH]), "git cannot answer"


@pytest.mark.parametrize("keep", [(), ("--keep",)], ids=["tree-removed", "tree-kept"])
def test_a_landed_comment_that_only_ci_can_test_keeps_its_ci(repo, keep):
    """A JavaScript test opens the changed file: before and after the merge, only `ci` runs it."""
    _commit(repo, "tests/mod.test.js", "fs.readFileSync('src/mod.py')\n")
    it = _claimed(repo)
    _commit(W.load_path(repo, it.worktree), PATH, "x = 1  # one\n")
    cfg = Config.load(repo)
    cfg.gates.inert_change_tier = "on"
    assert not diff_is_trivial(it, cfg, repo, [PATH])
    it = _merge(repo, *keep)
    assert not diff_is_trivial(it, cfg, repo, [PATH])
    _git(repo, "rm", "-q", "tests/mod.test.js")
    _git(repo, "commit", "-qm", "no reader")
    assert diff_is_trivial(it, cfg, repo, [PATH])


def _docs_pipeline(repo) -> tuple[list[str], bool]:
    """(the pipeline of T1, an independent reviewer is asked for) as `complete` sees it."""
    cfg, state = Config.load(repo), _state(repo)
    it = state.items["T1"]
    paths = CO.changed_paths(repo, it)
    status = G.status(state, cfg, "T1", None, diff=lambda: paths, repo=repo)
    return status.pipeline, CO.needs_independent_reviewer(it, cfg, paths, repo)


@pytest.mark.parametrize("how", ["by someone else", "by a plain merge"])
def test_a_landing_that_shows_only_a_document_keeps_the_review_of_its_logic(repo, how):
    """The base had the item's logic before `ddflow merge`, so the landing adds the document only."""
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    _commit(tree, PATH, "x = 2\n")
    _git(repo, "add", "-A")
    if how == "by someone else":
        _commit(repo, PATH, "x = 2\n")
    else:
        _git(repo, "commit", "-qm", "records", "--allow-empty")
        _git(repo, "merge", "-q", "--no-ff", "--no-edit", it.branch)
    _commit(tree, "docs/a.md", "words\n")
    it = _merge(repo)
    assert CO.changed_paths(repo, it) == ["docs/a.md"]
    pipeline, reviewer = _docs_pipeline(repo)
    assert pipeline == Config.load(repo).gates.task_pipeline and reviewer
    assert not diff_is_trivial(it, Config.load(repo), repo, ["docs/a.md"])


def test_a_landed_documents_task_stays_one(repo):
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    _commit(tree, "docs/a.md", "words\n")
    _commit(tree, "docs/b.md", "more words\n")
    _git(repo, "add", "-A")
    _commit(repo, "unrelated.py", "u = 1\n")
    _git(tree, "merge", "-q", "--no-edit", W.default_branch(repo))  # a sync is not its work
    _merge(repo)
    pipeline, reviewer = _docs_pipeline(repo)
    assert pipeline == Config.load(repo).gates.doc_pipeline and not reviewer


@pytest.mark.parametrize(("text", "trivial"), [("x = 1  # one\n", True), ("x = 2\n", False)])
def test_a_squashed_landing_is_judged_like_any_other(repo, text, trivial):
    """A squash makes one commit of the branch, which is then no ancestor of the base."""
    it = _claimed(repo)
    assert run_cli(repo, "config", "worktree.merge_strategy", "squash")[0] == 0
    _commit(W.load_path(repo, it.worktree), PATH, text)
    it = _merge(repo)
    assert not W.git(repo, "merge-base", "--is-ancestor", it.merged_head, it.landed_after).ok
    assert _judged(repo)[0] is trivial


def test_logic_written_while_syncing_is_the_items_own(repo):
    """The sync's merge commit holds an edit that neither side had."""
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    _commit(tree, "docs/a.md", "words\n")
    _git(repo, "add", "-A")
    _commit(repo, "unrelated.py", "u = 1\n")
    _git(tree, "merge", "-q", "--no-commit", "--no-ff", W.default_branch(repo))
    (tree / PATH).write_text("x = 2\n")
    _git(tree, "add", PATH)
    _git(tree, "commit", "-qm", "sync, and a change")
    _git(repo, "add", "-A")
    _commit(repo, PATH, "x = 2\n")
    it = _merge(repo)
    assert CO.changed_paths(repo, it) == ["docs/a.md"]
    pipeline, reviewer = _docs_pipeline(repo)
    assert pipeline == Config.load(repo).gates.task_pipeline and reviewer


@pytest.mark.parametrize("logic", [True, False])
def test_a_landing_recorded_by_hand_asks_the_branch_that_is_still_there(repo, logic):
    it = _claimed(repo)
    assert run_cli(repo, "update", "T1", "--add-globs", "docs/**", agent="a1")[0] == 0
    tree = W.load_path(repo, it.worktree)
    if logic:
        _commit(tree, PATH, "x = 2\n")
        _git(repo, "add", "-A")
        _commit(repo, PATH, "x = 2\n")
    _commit(tree, "docs/a.md", "words\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "records", "--allow-empty")
    _commit(repo, "docs/a.md", "words\n")
    sha = W.rev(repo, "HEAD")
    code, out, err = run_cli(repo, "update", "T1", "--landed", sha, agent="a1")
    assert code == 0, out + err
    it = _state(repo).items["T1"]
    assert it.landed_after == sha and not it.merged_head and it.branch
    pipeline, reviewer = _docs_pipeline(repo)
    gates = Config.load(repo).gates
    assert (pipeline == gates.task_pipeline) is logic and reviewer is logic
    _git(repo, "worktree", "remove", "--force", str(tree))
    _git(repo, "branch", "-D", it.branch)
    pipeline, reviewer = _docs_pipeline(repo)
    assert pipeline == gates.task_pipeline and reviewer, "what the branch held is not known now"


@pytest.mark.parametrize(("text", "trivial"), [("x = 1  # one\n", True), ("x = 2\n", False)])
def test_a_comment_the_base_had_already_beside_a_landed_document(repo, text, trivial):
    """The landing shows the document only; with comments and documents the item stays excused, as
    before the merge, and with logic it does not."""
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    _commit(tree, PATH, text)
    _commit(tree, "docs/a.md", "words\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "records", "--allow-empty")
    _commit(repo, PATH, text)
    cfg = Config.load(repo)
    cfg.gates.inert_change_tier = "on"
    assert diff_is_trivial(it, cfg, repo, [PATH, "docs/a.md"]) is trivial
    it = _merge(repo)
    paths = CO.changed_paths(repo, it)
    assert paths == ["docs/a.md"]
    assert diff_is_trivial(it, cfg, repo, paths) is trivial


def test_a_document_committed_straight_to_the_base_is_judged_alone(repo):
    """The item's branch is the base: what others commit there is not its work."""
    _claimed(repo, "--no-worktree")
    assert run_cli(repo, "update", "T1", "--add-globs", "docs/**", agent="a1")[0] == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "records", "--allow-empty")
    _commit(repo, "docs/a.md", "words\n")
    sha = W.rev(repo, "HEAD")
    _commit(repo, "other.py", "o = 1\n")
    code, out, err = run_cli(repo, "update", "T1", "--landed", sha, agent="a1")
    assert code == 0, out + err
    cfg = Config.load(repo)
    it = _state(repo).items["T1"]
    for branch in ("", W.default_branch(repo)):
        it.branch = branch
        assert diff_is_docs_only(it, cfg, ["docs/a.md"], repo)


def test_a_file_the_base_had_already_still_brings_the_test_that_reads_it(repo):
    """Only `ci` runs the JavaScript test of a.py; the landing shows b.py alone."""
    _commit(repo, "tests/a.test.js", "fs.readFileSync('src/a.py')\n")
    for name in ("a", "b"):
        _commit(repo, f"src/{name}.py", "x = 1\n")
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    for name in ("a", "b"):
        _commit(tree, f"src/{name}.py", "x = 1  # one\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "records", "--allow-empty")
    _commit(repo, "src/a.py", "x = 1  # one\n")
    cfg = Config.load(repo)
    cfg.gates.inert_change_tier = "on"
    it = _merge(repo)
    paths = CO.changed_paths(repo, it)
    assert paths == ["src/b.py"]
    assert not diff_is_trivial(it, cfg, repo, paths)
    _git(repo, "rm", "-q", "tests/a.test.js")
    _git(repo, "commit", "-qm", "no reader")
    assert diff_is_trivial(it, cfg, repo, paths)


@pytest.mark.parametrize("by_hand", [False, True])
def test_a_landed_branch_with_no_recorded_start_counts_as_code(repo, by_hand):
    """An adopted tree (operator, Q0082edb27a). Code of the branch that was moved to the base before,
    here by a fast-forward, is in no record: only the document shows."""
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    _commit(tree, "docs/a.md", "words\n")
    it = _merge(repo, "--keep")
    paths, cfg = CO.changed_paths(repo, it), Config.load(repo)
    assert paths == ["docs/a.md"] and diff_is_docs_only(it, cfg, paths, repo)
    it.base_sha = ""
    if by_hand:
        it.merged_head = ""
    assert not diff_is_docs_only(it, cfg, paths, repo)
    assert not diff_is_trivial(it, cfg, repo, paths)
    assert CO.needs_independent_reviewer(it, cfg, paths, repo)
    it.state = "done"
    assert diff_is_docs_only(it, cfg, paths, repo), "a finished item was judged when it finished"


def test_tests_edited_in_the_checkout_cannot_say_what_reads_a_landed_change(repo):
    _commit(repo, "tests/mod.test.js", "fs.readFileSync('src/mod.py')\n")
    it = _claimed(repo)
    _commit(W.load_path(repo, it.worktree), PATH, "x = 1  # one\n")
    cfg = Config.load(repo)
    cfg.gates.inert_change_tier = "on"
    it = _merge(repo)
    (repo / "tests" / "mod.test.js").unlink()
    assert not diff_is_trivial(it, cfg, repo, [PATH])
    _git(repo, "rm", "-q", "tests/mod.test.js")
    _git(repo, "commit", "-qm", "no reader")
    (repo / "src" / "other.py").write_text("somebody else's work\n")
    _git(repo, "add", "src/other.py")
    assert diff_is_trivial(it, cfg, repo, [PATH]), "an edit that is no test says nothing"


def test_files_git_cannot_list_never_mean_that_no_test_reads_the_change(repo, monkeypatch):
    from ddflow.services import docsonly as DO

    it = _claimed(repo)
    _commit(W.load_path(repo, it.worktree), PATH, "x = 1  # one\n")
    cfg = Config.load(repo)
    cfg.gates.inert_change_tier = "on"
    it = _merge(repo)
    assert diff_is_trivial(it, cfg, repo, [PATH])
    real = DO.GIT.files
    monkeypatch.setattr(
        DO.GIT, "files", lambda tree, kind="all", **kw: None if kind == "all" else real(tree, kind, **kw)
    )  # fmt: skip
    assert not diff_is_trivial(it, cfg, repo, [PATH])


def test_logic_the_base_wrote_too_is_the_bases_after_a_sync_before_and_after_the_merge(repo):
    """One rule on both sides of the merge (operator, Q01ea505abb): what is left of the change on top
    of the synced base is a comment."""
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    _commit(tree, PATH, "x = 2\n")
    _git(repo, "add", "-A")
    _commit(repo, PATH, "x = 2\n")
    _git(tree, "merge", "-q", "--no-edit", W.default_branch(repo))
    _commit(tree, PATH, "x = 2  # two\n")
    cfg = Config.load(repo)
    before = diff_is_trivial(it, cfg, repo, [PATH])
    it = _merge(repo)
    assert before is diff_is_trivial(it, cfg, repo, [PATH]) is True


@pytest.mark.parametrize("landed", [False, True])
def test_a_pipeline_the_project_pinned_for_tasks_is_kept_for_documents(repo, landed):
    """`[gates].kind_pipelines` names `task`: a documents-only change runs that pipeline whole."""
    it = _claimed(repo)
    _commit(W.load_path(repo, it.worktree), "docs/a.md", "words\n")
    cfg = Config.load(repo)
    cfg.gates.inert_change_tier = "on"
    cfg.gates.kind_pipelines = {"task": ["rules", "critic", "ci", "merge"]}
    if landed:
        it = _merge(repo)
    assert not diff_is_trivial(it, cfg, repo, ["docs/a.md"])
    assert CO.needs_independent_reviewer(it, cfg, ["docs/a.md"], repo)


def test_a_source_file_that_embedded_the_change_counts_as_an_edited_reader(repo):
    """`src/embed.go` builds the document into the program; an uncommitted edit drops the mark."""
    embed = "package src\n\n//go:embed docs/a.md\nvar doc string\n"
    _commit(repo, "src/embed.go", embed)
    it = _claimed(repo)
    tree = W.load_path(repo, it.worktree)
    _commit(tree, PATH, "x = 1  # one\n")
    _commit(tree, "docs/a.md", "words\n")
    cfg = Config.load(repo)
    cfg.gates.inert_change_tier = "on"
    it = _merge(repo)
    paths = CO.changed_paths(repo, it)
    assert not diff_is_trivial(it, cfg, repo, paths)
    (repo / "src" / "embed.go").write_text("package src\n")
    assert not diff_is_trivial(it, cfg, repo, paths), "its committed version reads the document"
    _git(repo, "commit", "-qam", "no embed")
    (repo / "src" / "embed.go").write_text("package src\n\n// a note\n")
    assert diff_is_trivial(it, cfg, repo, paths)
