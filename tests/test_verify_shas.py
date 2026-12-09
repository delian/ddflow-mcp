"""`verify shas`: a recorded sha that history rewriting orphaned is reported with its
patch-id equivalent; a missing sha for a merged item is reported; a doc-only completion
with no sha stays fine."""

from __future__ import annotations

from helpers import git as _git

from ddflow.infra.log import EventLog
from ddflow.services import verify_shas as VS


def _commit(repo, name, text, msg):
    p = repo / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def _repo_with_rewrite(repo):
    _commit(repo, "seed.txt", "s\n", "seed commit")
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "checkout", "-qb", "side")
    old = _commit(repo, "feat.py", "x = 1\n", "add feature file")
    _git(repo, "checkout", "-q", branch)
    _commit(repo, "other.txt", "o\n", "unrelated work")
    _git(repo, "cherry-pick", old)
    twin = _git(repo, "rev-parse", "HEAD")
    assert twin != old
    return old, twin


def test_a_rewritten_sha_is_reported_with_its_patch_id_equivalent(repo):
    old, twin = _repo_with_rewrite(repo)
    row = VS.check_item(repo, {"sha": old, "done": {"files": ["feat.py"]}}, item="T1")
    assert row.status == VS.REWRITTEN
    assert row.equivalent == twin
    assert row.how == "patch-id"
    assert "rewritten, equivalent" in row.line()


def test_a_sha_on_main_is_ok(repo):
    _, twin = _repo_with_rewrite(repo)
    assert VS.check_item(repo, {"sha": twin, "done": {}}, item="T1").status == VS.OK


def test_a_sha_with_no_equivalent_is_missing(repo):
    _commit(repo, "seed.txt", "s\n", "seed commit")
    row = VS.check_item(repo, {"sha": "1" * 40, "done": {"files": ["nope.py"]}}, item="T1")
    assert row.status == VS.MISSING


def test_no_sha_for_a_merged_item_is_missing_but_doc_only_is_fine(repo):
    _commit(repo, "seed.txt", "s\n", "seed commit")
    merged = VS.check_item(repo, {"sha": "", "done": {}}, item="T1", merged_sha="a" * 40)
    assert merged.status == VS.MISSING
    assert VS.check_item(repo, {"sha": "", "done": {}}, item="T2").status == VS.NONE


def test_verify_shas_cli_names_the_equivalent_and_fails_on_missing(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    old, twin = _repo_with_rewrite(repo)
    run_cli(repo, "task", "add", "T-RW", "--title", "T-RW fixture", "--globs", "feat.py")
    run_cli(repo, "complete", "T-RW", "--sha", old, "--force")
    code, out, err = run_cli(repo, "verify", "--shas", "T-RW")
    assert code == 0, out + err
    assert "rewritten, equivalent " + twin[:10] in out
    run_cli(repo, "task", "add", "T-GONE", "--title", "T-GONE fixture", "--globs", "gone.py")
    # A pre-validation historical event is the case this checker exists to diagnose.
    EventLog(repo).append("item.completed", "T-GONE", {"kind": "task", "sha": "1" * 40})
    code, out, err = run_cli(repo, "verify", "--shas", "T-GONE")
    assert code == 1 and "missing" in out + err


def test_a_later_commit_touching_the_same_file_is_not_the_rewritten_landing(repo):
    _commit(repo, "seed.txt", "s\n", "seed commit")
    _commit(repo, "pkg/a.py", "x = 1\n", "later typo fix in a")
    row = VS.check_item(repo, {"sha": "1" * 40, "done": {"files": ["pkg/a.py"]}}, item="T1")
    assert row.status == VS.MISSING


def test_verify_tool_refuses_shas_with_another_mode(repo):
    from ddflow.api.verify import verify_tool

    out = verify_tool(repo, id="T1", shas=True, pack_=True)
    assert out.exit != 0
    out = verify_tool(repo, id="T1", phase="P", shas=True)
    assert out.exit != 0


def test_item_id_in_a_longer_id_is_not_a_match_and_a_different_diff_is_not_a_twin(repo):
    _commit(repo, "seed.txt", "s\n", "seed commit")
    _git(repo, "checkout", "-qb", "side")
    old = _commit(repo, "pkg/a.py", "x = 1\n", "T1 add a")
    _git(repo, "checkout", "-q", "-")
    _commit(repo, "pkg/a.py", "x = 2\n", "T1 typo in a")
    assert (
        VS.check_item(repo, {"sha": old, "done": {"files": ["pkg/a.py"]}}, item="T1").status
        == VS.MISSING
    )
    gone = {"sha": "1" * 40, "done": {"files": ["pkg/b.py"]}}
    _commit(repo, "pkg/b.py", "y = 1\n", "Merge T10")
    assert VS.check_item(repo, gone, item="T1").status == VS.MISSING


def test_a_landed_path_match_must_be_unambiguous_and_a_revert_is_not_a_landing(repo):
    _commit(repo, "seed.txt", "s\n", "seed commit")
    only = _commit(repo, "pkg/c.py", "z = 1\n", "T1 add c")
    _commit(repo, "pkg/c.py", "z = 0\n", "Revert T1 add c")
    led = {"sha": "1" * 40, "done": {"files": ["pkg/c.py"]}}
    row = VS.check_item(repo, led, item="T1")
    assert row.status == VS.REWRITTEN and row.equivalent == only
    _commit(repo, "pkg/c.py", "z = 2\n", "Land T1 for real")
    assert VS.check_item(repo, led, item="T1").status == VS.MISSING


def test_verify_cli_refuses_shas_with_a_second_target_or_pack(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    _commit(repo, "seed.txt", "s\n", "seed commit")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "seed.txt")
    run_cli(repo, "complete", "T1", "--sha", _git(repo, "rev-parse", "HEAD"), "--force")
    code, out, err = run_cli(repo, "verify", "--shas", "T1")
    assert code == 0, out + err  # the target alone is valid: only the extra option can fail
    code, out, err = run_cli(repo, "verify", "--shas", "T1", "--phase", "P")
    assert code != 0 and "no other option" in out + err
    code, out, err = run_cli(repo, "verify", "--shas", "T1", "--pack")
    assert code != 0 and "no other option" in out + err


def test_a_commit_that_says_it_reverts_the_item_is_not_its_landing(repo):
    _commit(repo, "seed.txt", "s\n", "seed commit")
    _commit(repo, "pkg/d.py", "w = 1\n", "fix: revert T1 parser change")
    led = {"sha": "1" * 40, "done": {"files": ["pkg/d.py"]}}
    assert VS.check_item(repo, led, item="T1").status == VS.MISSING


def test_a_subject_with_reversible_is_still_a_landing(repo):
    _commit(repo, "seed.txt", "s\n", "seed commit")
    only = _commit(repo, "pkg/e.py", "v = 1\n", "T1: make the parser change reversible")
    led = {"sha": "1" * 40, "done": {"files": ["pkg/e.py"]}}
    assert VS.check_item(repo, led, item="T1").equivalent == only
