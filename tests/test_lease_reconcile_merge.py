"""B-lease-reconcile-merge: merging files another item changed since this one forked records
`merge.reconciled`, and complete is refused until the affected tests pass on the reconciled
tree (D-lease-hold-limit-r2, D-gate-economy-r3)."""

from __future__ import annotations

import pytest
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import completion as CM


def _state(repo):
    return fold(EventLog(repo).read_all())


def _head(repo) -> str:
    import subprocess

    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _reconciled(repo, item: str, files: list[str]) -> None:
    head = _head(repo)
    EventLog(repo).append("merge.reconciled", item, {"files": files, "base": head, "main": head})


def test_reconcile_tests_defaults_to_affected(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    assert Config.load(repo).lease.reconcile_tests == "affected"


def test_a_reconciled_merge_folds_onto_the_item_and_refuses_complete(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    _reconciled(repo, "T1", ["src/x.py"])
    st = _state(repo)
    assert st.items["T1"].reconciled["files"] == ["src/x.py"]
    v = CM.verdict(st, Config.load(repo), "T1", repo=repo, model="claude-sonnet-5-5")
    assert any("reconciled src/x.py" in b for b in v.blockers), v.blockers


def test_off_disables_the_reconcile_guard(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    run_cli(repo, "config", "--set", "lease.reconcile_tests", "off")
    _reconciled(repo, "T1", ["src/x.py"])
    st = _state(repo)
    v = CM.verdict(st, Config.load(repo), "T1", repo=repo, model="claude-sonnet-5-5")
    assert not any("reconciled" in b for b in v.blockers), v.blockers


def test_a_reconciled_merge_with_a_passed_ci_completes(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    _reconciled(repo, "T1", ["src/x.py"])
    # A passed ci gate recorded AFTER the reconcile (on the reconciled tree, its selection
    # reached by the reconciled src/x.py) is the affected-tests evidence.
    run_cli(
        repo,
        "gate",
        "record",
        "T1",
        "ci",
        "--outcome",
        "passed",
        "--evidence",
        "affected tests on the reconciled tree: tests/test_x.py (reached by src/x.py)",
    )
    st = _state(repo)
    v = CM.verdict(st, Config.load(repo), "T1", repo=repo, model="claude-sonnet-5-5")
    assert not any("reconciled" in b for b in v.blockers), v.blockers


def test_a_stale_pre_reconcile_pass_does_not_clear_the_guard(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    # A ci pass recorded BEFORE the reconcile ran on the pre-merge tree: it must NOT clear
    # the reconcile guard, which asks for the tests on the RECONCILED tree.
    run_cli(
        repo, "gate", "record", "T1", "ci", "--outcome", "passed", "--evidence", "pre-merge run"
    )
    _reconciled(repo, "T1", ["src/x.py"])
    st = _state(repo)
    v = CM.verdict(st, Config.load(repo), "T1", repo=repo, model="claude-sonnet-5-5")
    assert any("reconciled src/x.py" in b for b in v.blockers), v.blockers


def test_a_post_reconcile_ci_pass_does_not_clear_the_guard_under_full(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    run_cli(repo, "config", "--set", "lease.reconcile_tests", "full")
    _reconciled(repo, "T1", ["src/x.py"])
    # Under 'full', a ci pass (the selection) is NOT enough: only the whole suite passes.
    run_cli(
        repo, "gate", "record", "T1", "ci", "--outcome", "passed", "--evidence", "selected tests"
    )
    st = _state(repo)
    v = CM.verdict(st, Config.load(repo), "T1", repo=repo, model="claude-sonnet-5-5")
    assert any("reconciled src/x.py" in b for b in v.blockers), v.blockers


def test_an_unknown_reconcile_fails_closed_and_still_blocks(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    # The merge could not read the changed files (git could not answer): the reconcile
    # records `unknown` and complete stays blocked, never silently cleared.
    EventLog(repo).append(
        "merge.reconciled",
        "T1",
        {"files": [], "base": "0" * 40, "main": "0" * 40, "unknown": True},
    )
    st = _state(repo)
    assert st.items["T1"].reconciled["unknown"] is True
    v = CM.verdict(st, Config.load(repo), "T1", repo=repo, model="claude-sonnet-5-5")
    assert any("could not read" in b for b in v.blockers), v.blockers


def test_a_post_reconcile_pass_on_another_tree_needs_reconciled_tree_evidence(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    EventLog(repo).append(
        "merge.reconciled",
        "T1",
        {"files": ["src/x.py"], "base": "a" * 40, "main": "b" * 40},
    )
    # A unit_tests pass recorded at/after the reconcile that names NEITHER the reconciled
    # commit nor the reconciled file is a stale pre-merge run, not proof the suite ran on
    # the reconciled tree: the guard must still hold.
    run_cli(
        repo,
        "gate",
        "record",
        "T1",
        "unit_tests",
        "--outcome",
        "passed",
        "--evidence",
        "pre-merge run",
    )
    st = _state(repo)
    v = CM.verdict(st, Config.load(repo), "T1", repo=repo, model="claude-sonnet-5-5")
    assert any("reconciled src/x.py" in b for b in v.blockers), v.blockers


def test_a_pass_naming_the_file_but_a_different_tree_stays_fail_closed(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    EventLog(repo).append(
        "merge.reconciled",
        "T1",
        {"files": ["src/x.py"], "base": "a" * 40, "main": "b" * 40},
    )
    # The evidence mentions the reconciled file, but its `tree_sha` names a DIFFERENT commit:
    # that is a stale checkout, not proof the suite ran on the reconciled tree.
    EventLog(repo).append(
        "gate.passed",
        "T1",
        {
            "gate": "unit_tests",
            "evidence": {
                "tree_sha": "c" * 12 + "+clean",
                "note": "pre-merge suite, touched src/x.py",
            },
        },
    )
    st = _state(repo)
    v = CM.verdict(st, Config.load(repo), "T1", repo=repo, model="claude-sonnet-5-5")
    assert any("reconciled src/x.py" in b for b in v.blockers), v.blockers


def test_a_tree_sha_merely_containing_the_reconciled_prefix_stays_fail_closed(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    EventLog(repo).append(
        "merge.reconciled",
        "T1",
        {"files": ["src/x.py"], "base": "a" * 40, "main": "b" * 40},
    )
    # `tree_sha` names a DIFFERENT commit whose hash merely CONTAINS the reconciled prefix; it
    # does not START with it, so the run was not on the reconciled tree: the guard must hold.
    EventLog(repo).append(
        "gate.passed",
        "T1",
        {
            "gate": "unit_tests",
            "evidence": {"tree_sha": "deadbeef" + "b" * 12 + "+clean", "note": "touched src/x.py"},
        },
    )
    st = _state(repo)
    v = CM.verdict(st, Config.load(repo), "T1", repo=repo, model="claude-sonnet-5-5")
    assert any("reconciled src/x.py" in b for b in v.blockers), v.blockers


def test_a_pass_with_only_a_note_containing_the_path_is_not_tree_evidence(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    EventLog(repo).append(
        "merge.reconciled",
        "T1",
        {"files": ["flow.py"], "base": "a" * 40, "main": "b" * 40},
    )
    # A note that merely CONTAINS the reconciled path as a substring ("flow.py" inside
    # "overflow.py") is free text, not WHERE the run ran: with no `tree_sha` the guard stays
    # closed (it cannot prove the run sat on the reconciled tree).
    EventLog(repo).append(
        "gate.passed",
        "T1",
        {"gate": "unit_tests", "evidence": {"note": "overflow.py still green"}},
    )
    st = _state(repo)
    v = CM.verdict(st, Config.load(repo), "T1", repo=repo, model="claude-sonnet-5-5")
    assert any("reconciled flow.py" in b for b in v.blockers), v.blockers


def test_a_missing_base_sha_records_an_unknown_reconcile_fail_closed(repo):
    import subprocess

    from ddflow.api.lifecycle.merge import _record_reconciled

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")

    def rev(ref: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), "rev-parse", ref],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    landed_before = rev("HEAD")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "x.py").write_text("x\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "item change"], check=True)
    branch_head = rev("HEAD")

    class It:
        base_sha = ""

    _record_reconciled(
        repo,
        Config.load(repo),
        EventLog(repo),
        It(),
        "T1",
        landed_before,
        landed_before,
        branch_head,
    )
    # No recorded fork means the fork is unanswerable, so the reconcile fails CLOSED with an
    # `unknown` stamp over MY files instead of silently skipping an overlapping merge.
    st = _state(repo)
    assert st.items["T1"].reconciled["unknown"] is True
    assert "src/x.py" in st.items["T1"].reconciled["files"]


def _git(repo, *args: str) -> str:
    import subprocess

    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_file(repo, rel: str, text: str, msg: str) -> str:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def _reconciled_then_gate(repo, merge_sha: str, run_sha: str) -> list[str]:
    """Record a reconcile landing at ``merge_sha`` and a unit_tests pass whose `tree_sha` names
    ``run_sha``; the blockers that name the reconcile."""
    EventLog(repo).append(
        "merge.reconciled", "T1", {"files": ["src/x.py"], "base": merge_sha, "main": merge_sha}
    )
    EventLog(repo).append(
        "gate.passed",
        "T1",
        {"gate": "unit_tests", "evidence": {"tree_sha": run_sha[:12] + "+clean"}},
    )
    v = CM.verdict(_state(repo), Config.load(repo), "T1", repo=repo, model="claude-sonnet-5-5")
    return [b for b in v.blockers if "reconciled" in b]


def test_a_gate_run_after_the_events_commit_that_follows_the_merge_clears_the_guard(repo):
    # Bc4493be9c1: merge records main=M, then ddflow commits `events: merge <item>` on top, so
    # a `gate run` records that LATER commit; it is the reconciled tree plus event shards only.
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    merge = _commit_file(repo, "src/x.py", "x\n", "merge T1")
    run = _commit_file(repo, ".ddflow/events/alpha.jsonl", '{"k":1}\n', "events: merge T1")
    assert not _reconciled_then_gate(repo, merge, run)


def test_a_gate_run_on_a_descendant_that_changed_source_stays_blocked(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    merge = _commit_file(repo, "src/x.py", "x\n", "merge T1")
    _commit_file(repo, ".ddflow/events/alpha.jsonl", '{"k":1}\n', "events: merge T1")
    run = _commit_file(repo, "src/y.py", "y\n", "more work")
    assert _reconciled_then_gate(repo, merge, run)


def test_a_gate_run_on_a_commit_that_does_not_descend_from_the_merge_stays_blocked(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    old = _commit_file(repo, ".ddflow/events/alpha.jsonl", '{"k":1}\n', "events before")
    merge = _commit_file(repo, "src/x.py", "x\n", "merge T1")
    assert _reconciled_then_gate(repo, merge, old)


def _fork_scenario(repo, item_files: dict[str, str], main_files: dict[str, str]):
    """A fork commit, an item branch changing ``item_files`` and `main` moving on over
    ``main_files``; returns (fork, landed_before, branch_head) with `main` checked out."""
    _git(repo, "add", "-A")  # the project's own log first, so a checkout never drops it
    _git(repo, "commit", "-qm", "project state", "--allow-empty")
    _git(repo, "checkout", "-q", "-b", "main-line")
    fork = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "item")
    for rel, text in item_files.items():
        _commit_file(repo, rel, text, f"item: {rel}")
    branch_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main-line")
    for rel, text in main_files.items():
        _commit_file(repo, rel, text, f"main: {rel}")
    return fork, _git(repo, "rev-parse", "HEAD"), branch_head


def _record(repo, fork: str, landed_before: str, branch_head: str):
    from ddflow.api.lifecycle.merge import _record_reconciled

    class It:
        base_sha = fork

    _record_reconciled(
        repo,
        Config.load(repo),
        EventLog(repo),
        It(),
        "T1",
        landed_before,
        landed_before,
        branch_head,
    )
    return _state(repo).items["T1"].reconciled


def test_event_shards_and_blobs_alone_are_not_a_reconcile(repo):
    # B111590cbc4: every parallel landing appends to its own shard and adds content-addressed
    # blobs; the log layer is union-merged and no test covers it, so it is not owed a run.
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    log_layer = {".ddflow/events/other-agent.jsonl": "a\n", ".ddflow/blobs/ab/abcd.json": "{}\n"}
    fork, before, head = _fork_scenario(
        repo,
        log_layer | {"src/mine.py": "m\n"},
        {
            ".ddflow/events/other-agent.jsonl": "b\n",
            ".ddflow/blobs/ab/abcd.json": "[]\n",
            "src/o.py": "o\n",
        },
    )
    assert not _record(repo, fork, before, head)


def test_a_reconcile_names_only_the_source_files_not_the_log_layer(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/x.py")
    fork, before, head = _fork_scenario(
        repo,
        {"src/x.py": "mine\n", ".ddflow/events/other-agent.jsonl": "a\n"},
        {
            "src/x.py": "theirs\n",
            ".ddflow/events/other-agent.jsonl": "b\n",
            ".ddflow/blobs/ab/c.json": "{}\n",
        },
    )
    assert _record(repo, fork, before, head)["files"] == ["src/x.py"]


@pytest.mark.parametrize("name", ["src/caf\u00e9.py", 'src/say "hi".py', "src/[x].py"])
def test_a_reconcile_of_a_file_with_an_unusual_name_is_recorded(repo, name):
    # B26ba21fec1: git quotes such a name in a plain listing, so it matched nothing and the
    # landing over another item's change of the same file asked for no tests.
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/**")
    fork, before, head = _fork_scenario(repo, {name: "mine\n"}, {name: "theirs\n"})
    assert _record(repo, fork, before, head)["files"] == [name]


def test_a_file_the_branch_already_carries_as_main_has_it_is_no_reconcile(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/**")
    same = {"src/caf\u00e9.py": "same\n"}
    fork, before, head = _fork_scenario(repo, same, same)
    assert not _record(repo, fork, before, head)


def test_a_file_the_item_renamed_while_main_changed_it_is_a_reconcile(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/**")
    body = "".join(f"line {n}\n" for n in range(30))
    _commit_file(repo, "src/old.py", body, "before the fork")
    fork, before, _ = _fork_scenario(repo, {}, {"src/old.py": body + "main\n"})
    _git(repo, "checkout", "-q", "item")
    _git(repo, "mv", "src/old.py", "src/new.py")
    _git(repo, "commit", "-qm", "item: rename")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main-line")
    assert _record(repo, fork, before, head)["files"] == ["src/old.py"]
