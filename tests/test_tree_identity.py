"""One tree identity in gate evidence (B-uni-tree-identity).

A gate used to record TWO identities of the tree it ran on: ``tree_sha`` (HEAD plus a
digest of the porcelain, the diff text and the untracked files) and ``source_tree`` (the exact content manifest). Now it records ``tree_sha`` alone,
derived from HEAD plus the manifest: ``<head12>+clean`` for a clean tree and
``<head12>+st:<id>`` otherwise. Evidence already in the log keeps its meaning: the legacy
fingerprint spellings, and a ``source_tree`` field beside them, are read as before.

The first half pins how recorded evidence is READ (it passes before and after); the
second half is the new identity.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git as _git

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import gates as G
from ddflow.services.gates import evidence as EV
from ddflow.services.gates import outcomes


@pytest.fixture
def adopted(repo: Path) -> Path:
    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    return repo


def _passed(repo: Path, evidence: dict) -> None:
    EventLog(repo, "agent-x").append(
        "gate.passed",
        "T1",
        {"gate": "unit_tests", "by": "agent-x", "reason": "", "evidence": evidence},
    )


def _stale(repo: Path, *, landed: str = ""):
    st = fold(EventLog(repo).read_all(), strict=False)
    return outcomes.stale_evidence_detail(st, Config.load(repo), "T1", repo, landed=landed)


def _legacy_both(repo: Path) -> dict:
    """The two fields a gate recorded before this change, taken on the tree as it is."""
    return {
        "command": "true",
        "exit": 0,
        "tree_sha": G.tree_fingerprint(repo),
        "source_tree": G.source_tree(repo),
    }


# -- reading evidence that is already in the log (pins) ------------------------------------


def test_legacy_evidence_with_both_fields_is_fresh_on_the_same_dirty_tree(adopted):
    (adopted / "a.py").write_text("a = 1\n")
    _passed(adopted, _legacy_both(adopted))
    assert _stale(adopted) == []


def test_legacy_evidence_with_both_fields_is_stale_after_an_edit(adopted):
    (adopted / "a.py").write_text("a = 1\n")
    _passed(adopted, _legacy_both(adopted))
    (adopted / "a.py").write_text("a = 2\n")
    notes = _stale(adopted)
    assert [n.gate for n in notes] == ["unit_tests"] and not notes[0].unverified


def test_legacy_evidence_with_both_fields_is_fresh_once_the_edits_are_committed(adopted):
    (adopted / "a.py").write_text("a = 1\n")
    _passed(adopted, _legacy_both(adopted))
    _git(adopted, "add", "a.py")
    _git(adopted, "commit", "-qm", "a")
    assert _stale(adopted) == []


def test_legacy_fingerprint_only_evidence_on_a_dirty_tree_compares_the_fingerprint(adopted):
    (adopted / "a.py").write_text("a = 1\n")
    _passed(adopted, {"command": "true", "exit": 0, "tree_sha": G.tree_fingerprint(adopted)})
    assert _stale(adopted) == []
    (adopted / "a.py").write_text("a = 2\n")
    assert [n.gate for n in _stale(adopted)] == ["unit_tests"]


# -- the new identity ----------------------------------------------------------------------


def test_a_clean_tree_is_spelled_as_before(adopted):
    assert G.tree_identity(adopted) == G.tree_fingerprint(adopted)
    assert G.tree_identity(adopted).endswith("+clean")


def test_a_dirty_tree_is_head_plus_its_content_id(adopted):
    (adopted / "a.py").write_text("a = 1\n")
    head = _git(adopted, "rev-parse", "HEAD")[:12]
    assert G.tree_identity(adopted) == f"{head}+{G.source_tree(adopted)}"
    assert G.tree_identity(adopted).split("+", 1)[1].startswith("st:")


def test_outside_a_repository_there_is_no_identity(tmp_path):
    assert G.tree_identity(tmp_path) == ""


def test_the_identity_moves_when_an_already_modified_tracked_binary_is_re_edited(adopted):
    (adopted / "blob.bin").write_bytes(b"\x00\x01first")
    _git(adopted, "add", "blob.bin")
    _git(adopted, "commit", "-qm", "blob")
    (adopted / "blob.bin").write_bytes(b"\x00\x01second")
    first = G.tree_identity(adopted)
    (adopted / "blob.bin").write_bytes(b"\x00\x01third!")
    assert G.tree_identity(adopted) != first


def test_the_identity_ignores_ddflow_bookkeeping(adopted):
    (adopted / "a.py").write_text("a = 1\n")
    before = G.tree_identity(adopted)
    (adopted / ".ddflow" / "noise.jsonl").write_text("{}\n")
    assert G.tree_identity(adopted) == before


def test_recorded_content_reads_the_new_and_the_legacy_spellings(adopted):
    (adopted / "a.py").write_text("a = 1\n")
    new = G.tree_identity(adopted)
    assert G.recorded_content(new) == G.source_tree(adopted)
    assert G.recorded_content(new, "st:other") == "st:other", "a recorded source_tree wins"
    assert G.recorded_content(G.tree_fingerprint(adopted)) == ""
    assert G.recorded_content("abc+clean") == ""
    assert G.recorded_content("") == ""


def test_new_evidence_is_fresh_on_the_same_tree_and_stale_after_an_edit(adopted):
    (adopted / "a.py").write_text("a = 1\n")
    _passed(adopted, {"command": "true", "exit": 0, "tree_sha": G.tree_identity(adopted)})
    assert _stale(adopted) == []
    (adopted / "a.py").write_text("a = 2\n")
    notes = _stale(adopted)
    assert [n.gate for n in notes] == ["unit_tests"] and not notes[0].unverified


def test_new_evidence_on_uncommitted_edits_is_fresh_once_they_are_committed(adopted):
    (adopted / "a.py").write_text("a = 1\n")
    _passed(adopted, {"command": "true", "exit": 0, "tree_sha": G.tree_identity(adopted)})
    _git(adopted, "add", "a.py")
    _git(adopted, "commit", "-qm", "a")
    assert _stale(adopted) == []


def test_a_gate_run_records_the_one_identity(adopted):
    (adopted / ".ddflow" / "gates.toml").write_text('[gate.unit_tests]\ncommand = "true"\n')
    gdef = G.load_gates(adopted, Config.load(adopted))["unit_tests"]
    (adopted / "a.py").write_text("a = 1\n")
    ev = G.run_command_gate(gdef, adopted)[1]
    assert ev["tree_sha"] == G.tree_identity(adopted)
    assert "source_tree" not in ev


def _unborn(path: Path) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    return path


def test_before_the_first_commit_the_content_is_still_named(tmp_path):
    """`git init`, scaffold, run a gate: there is no HEAD, but the manifest exists. It used
    to be recorded as `source_tree` beside an empty fingerprint; the one identity keeps it
    (`+st:...`, no commit part) rather than recording nothing."""
    work = _unborn(tmp_path / "fresh")
    (work / "a.py").write_text("a = 1\n")
    ident = G.tree_identity(work)
    assert ident.startswith("+st:")
    assert G.recorded_content(ident) == G.source_tree(work)
    (work / "a.py").write_text("a = 2\n")
    assert G.tree_identity(work) != ident


def test_evidence_taken_before_the_first_commit_goes_stale_on_an_edit(adopted, tmp_path):
    work = _unborn(tmp_path / "fresh")
    (work / "a.py").write_text("a = 1\n")
    _passed(adopted, {"command": "true", "exit": 0, "tree_sha": G.tree_identity(work)})
    st = fold(EventLog(adopted).read_all(), strict=False)
    cfg = Config.load(adopted)
    assert outcomes.stale_evidence_detail(st, cfg, "T1", work) == []
    (work / "a.py").write_text("a = 2\n")
    notes = outcomes.stale_evidence_detail(st, cfg, "T1", work)
    assert [n.gate for n in notes] == ["unit_tests"] and not notes[0].unverified


def test_a_fingerprint_spelled_dirty_value_is_compared_as_a_fingerprint(adopted):
    """The fallback `tree_identity` emits when no manifest can be taken, and what an older
    gate recorded: not an `st:` id, and not HEAD's own tree -- an edit makes it stale."""
    (adopted / "a.py").write_text("a = 1\n")
    legacy = G.tree_fingerprint(adopted)
    assert not legacy.endswith("+clean") and G.recorded_content(legacy) == ""
    _passed(adopted, {"command": "true", "exit": 0, "tree_sha": legacy})
    (adopted / "a.py").write_text("a = 2\n")
    assert [n.gate for n in _stale(adopted)] == ["unit_tests"]


def test_is_tree_reads_both_spellings_and_nothing(adopted):
    (adopted / "a.py").write_text("a = 1\n")
    assert G.is_tree(G.tree_identity(adopted), adopted)
    assert G.is_tree(G.tree_fingerprint(adopted), adopted)
    assert not G.is_tree("", adopted)
    (adopted / "a.py").write_text("a = 2\n")
    assert not G.is_tree("0" * 12 + "+st:other", adopted)
    _git(adopted, "add", "a.py")
    _git(adopted, "commit", "-qm", "a")
    legacy_clean = _git(adopted, "rev-parse", "HEAD")[:12] + "+" + G.LEGACY_CLEAN
    assert G.is_tree(legacy_clean, adopted), "the pre-fix spelling of a clean tree"


@pytest.mark.parametrize("fail", ["status", "diff"])
def test_a_failed_status_or_diff_reads_as_failed_not_clean(adopted, monkeypatch, fail):
    """B-dirt-parts-failed-diff-empty: a failed `git status` / `git diff` was folded into
    "" — indistinguishable from no changes — so a damaged object store let a dirty tree
    read as ``head+clean`` and a re-edit went unnoticed ("moved fp False id False"). A part
    git could not produce must digest a marker, exactly as ``_untracked_digest`` returns
    ``UNLISTED`` when the untracked listing cannot be read. Each part is pinned on its own,
    so a regression in either fallback alone still fails the test."""
    assert G.tree_identity(adopted).endswith("+clean")
    real = EV.GIT.run

    def bad_part(cwd: Path, *args: str):
        if args and args[0] == fail:
            return EV.GIT.GitResult(1, "", "corrupt object store")
        return real(cwd, *args)

    monkeypatch.setattr(EV.W, "git", bad_part)
    assert not G.tree_identity(adopted).endswith("+clean"), "a failed status/diff read as clean"
    assert not G.tree_fingerprint(adopted).endswith("+clean")
    _, parts = EV._dirt_parts(adopted)
    assert parts[0 if fail == "status" else 1] == EV.FAILED


def _without_the_blob(repo: Path) -> Path:
    """``a.py`` is committed and edited, and its committed blob is gone from the store: git can
    say THAT the file changed, but no longer how."""
    a = repo / "a.py"
    a.write_text("x = 1\n")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-qm", "a")
    oid = _git(repo, "rev-parse", "HEAD:a.py").strip()
    a.write_text("x = 2\n")
    (repo / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    assert not EV.W.git(repo, "diff", "HEAD").ok, "the store is not damaged enough"
    return a


def test_a_re_edit_is_noticed_although_a_blob_is_missing(adopted):
    """Bug Bf2ef1ebd82: the marker of a failed diff is a constant, so every edit of such a tree
    had one identity, and a pass from before the edit still counted."""
    a = _without_the_blob(adopted)
    ident, fp, tree = (f(adopted) for f in (G.tree_identity, G.tree_fingerprint, G.source_tree))
    assert tree and ident.endswith(tree), "the content can still be named"
    _passed(adopted, {"tree_sha": ident})
    assert _stale(adopted) == []
    a.write_text("x = 3\n")
    assert G.tree_identity(adopted) != ident
    assert G.tree_fingerprint(adopted) != fp
    assert [n.gate for n in _stale(adopted)] == ["unit_tests"]
    a.write_text("x = 2\n")
    assert (G.tree_identity(adopted), G.tree_fingerprint(adopted)) == (ident, fp)


def test_a_staged_re_edit_is_noticed_although_a_blob_is_missing(adopted):
    """Staged, the file equals the index and no listing names it; the index's own entry does."""
    a = _without_the_blob(adopted)
    _git(adopted, "add", "a.py")
    ident, fp = G.tree_identity(adopted), G.tree_fingerprint(adopted)
    a.write_text("x = 3\n")
    _git(adopted, "add", "a.py")
    assert not EV.W.git(adopted, "diff", "HEAD").ok
    assert G.tree_identity(adopted) != ident and G.tree_fingerprint(adopted) != fp


def test_the_content_named_without_the_blob_is_what_a_whole_store_names(adopted):
    a = _without_the_blob(adopted)
    damaged = G.source_tree(adopted)
    held = a.read_text()
    a.write_text("x = 1\n")
    _git(adopted, "hash-object", "-w", "a.py")
    a.write_text(held)
    assert EV.W.git(adopted, "diff", "HEAD").ok
    assert G.source_tree(adopted) == damaged


def test_a_re_edit_of_an_already_dirty_BINARY_moves_the_fingerprint(repo):
    """R-B95-binary-reedit: `git diff` shows a binary as "Binary files ... differ", yet its
    `index <old>..<new>` header carries the working copy's blob id, so the digest sees it.

    Same size on purpose: only the bytes differ. The filed claim said this was invisible.
    `tree_identity` has its own test above; this is the fingerprint, which reads the diff.
    """
    asset = repo / "asset.bin"
    asset.write_bytes(b"\0\1\2base----" * 100)
    _git(repo, "add", "asset.bin")
    _git(repo, "commit", "-qm", "binary")
    asset.write_bytes(b"\0\1\2edit-one" * 100)
    first = G.tree_fingerprint(repo)
    asset.write_bytes(b"\0\1\2edit-TWO" * 100)
    assert G.tree_fingerprint(repo) != first, "a re-edited binary did not move the fingerprint"
