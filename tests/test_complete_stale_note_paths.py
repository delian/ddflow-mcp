"""B-complete-different-tree-note-noisy: complete's "passed on a different tree" note for a
review gate compares only the paths the item changed (the round's `reviewed_paths`), and
names the ones that moved; a merge of main or an unrelated edit raises no note."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from ddflow.services import completion as C
from ddflow.services.gates.outcomes import StaleNote
from ddflow.services.gates.reviewed_paths import path_snapshot


def _git(d: Path, *a: str) -> None:
    subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True)


def _tree(tmp_path: Path) -> Path:
    d = tmp_path / "t"
    d.mkdir()
    _git(d, "init", "-q", "-b", "main")
    _git(d, "config", "user.email", "a@b")
    _git(d, "config", "user.name", "a")
    (d / "mine.py").write_text("1\n")
    (d / "other.py").write_text("1\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "base")
    return d


def _item(snapshot: dict[str, str]):
    rec = SimpleNamespace(outcome="passed", evidence={"reviewed_paths": snapshot})
    return SimpleNamespace(
        gates={"critic": rec, "ci": SimpleNamespace(outcome="passed", evidence={})}
    )


def _notes(gate: str = "critic") -> list[StaleNote]:
    return [StaleNote(gate, "it ran on abc; the working tree differs in other.py")]


def test_an_unrelated_change_raises_no_note(tmp_path):
    d = _tree(tmp_path)
    it = _item(path_snapshot(d, ["mine.py"]))
    (d / "other.py").write_text("2\n")  # main moved a file the item never touched
    assert C.refine_stale_notes(_notes(), it, d, "", ["mine.py"]) == []


def test_a_changed_reviewed_path_is_named(tmp_path):
    d = _tree(tmp_path)
    it = _item(path_snapshot(d, ["mine.py"]))
    (d / "mine.py").write_text("2\n")
    (d / "other.py").write_text("2\n")
    (out,) = C.refine_stale_notes(_notes(), it, d, "", ["mine.py"])
    assert "mine.py" in out.why and "other.py" not in out.why


def test_a_path_the_item_changes_now_and_the_round_never_saw_is_named(tmp_path):
    d = _tree(tmp_path)
    it = _item(path_snapshot(d, ["mine.py"]))
    (d / "other.py").write_text("2\n")
    (out,) = C.refine_stale_notes(_notes(), it, d, "", ["mine.py", "other.py"])
    assert "other.py" in out.why


def _matching_final_tree(tmp_path):
    from types import SimpleNamespace

    from ddflow.config import Config
    from ddflow.services import gates as G

    d = _tree(tmp_path)
    it = _item(path_snapshot(d, ["mine.py"]))
    it.base = subprocess.run(
        ["git", "-C", str(d), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    (d / "other.py").write_text("2\n")
    _git(d, "add", "other.py")
    _git(d, "commit", "-qm", "branch gained a file while review ran")
    head = subprocess.run(
        ["git", "-C", str(d), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    # The round's final tree matches HEAD, but its input snapshot did not include other.py.
    it.gates["critic"].evidence["tree_sha"] = f"{head}+clean"
    it.gates["critic"].evidence["review_kind"] = "full"
    state = SimpleNamespace(items={"T1": it})
    notes = G.stale_evidence_detail(state, Config(), "T1", d, landed=head)
    assert notes == [], "the whole-tree digest alone cannot expose the missing input file"
    return d, it, notes, head


def test_a_matching_final_tree_cannot_hide_unreviewed_new_files_B864dbb6c52(tmp_path):
    """B864dbb6c52: reviewed_paths stays authoritative when a commit lands mid-review."""
    d, it, notes, head = _matching_final_tree(tmp_path)
    (out,) = C.refine_stale_notes(notes, it, d, head, ["mine.py", "other.py"])
    assert "other.py" in out.why


def test_disjoint_reuse_cannot_hide_unreviewed_new_files_Ba2b258f157(tmp_path):
    """Ba2b258f157: the disjoint policy receives the same input-snapshot check."""
    d, it, notes, head = _matching_final_tree(tmp_path)
    (out,) = C.refine_stale_notes(notes, it, d, head, ["mine.py", "other.py"], reuse="disjoint")
    assert "other.py" in out.why


def test_an_unknown_changed_set_emits_no_synthetic_note_Bde337082cd(tmp_path):
    """Bde337082cd: no moved paths can be claimed when the changed set is unreadable."""
    d = _tree(tmp_path)
    it = _item(path_snapshot(d, ["mine.py"]))
    assert C.refine_stale_notes([], it, d, "", None) == []


def test_an_empty_snapshot_emits_no_synthetic_note_Bde337082cd(tmp_path):
    """Bde337082cd: an unreadable input snapshot is not proof of moved content."""
    d = _tree(tmp_path)
    it = _item({})
    assert C.refine_stale_notes([], it, d, "", ["mine.py"]) == []


def test_non_review_passed_gate_with_snapshot_is_not_candidate_Be19d4a3108(tmp_path):
    """Be19d4a3108: reviewed_paths appears on manual gate records too."""
    d, it, notes, head = _matching_final_tree(tmp_path)
    it.gates = {
        "research": SimpleNamespace(
            outcome="passed",
            evidence={
                "reviewed_paths": it.gates["critic"].evidence["reviewed_paths"],
                "tree_sha": f"{head}+clean",
            },
        )
    }
    assert C.refine_stale_notes(notes, it, d, head, ["mine.py", "other.py"]) == []


def test_a_landed_commit_is_compared_by_its_own_tree(tmp_path):
    d = _tree(tmp_path)
    it = _item(path_snapshot(d, ["mine.py"]))
    (d / "other.py").write_text("2\n")
    _git(d, "commit", "-qam", "unrelated")
    head = subprocess.run(
        ["git", "-C", str(d), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    (d / "mine.py").write_text("scratch\n")  # the checkout differs; the landed commit does not
    assert C.refine_stale_notes(_notes(), it, d, head, ["mine.py"]) == []


def test_a_gate_without_reviewed_paths_or_unknown_changes_keeps_its_note(tmp_path):
    d = _tree(tmp_path)
    it = _item(path_snapshot(d, ["mine.py"]))
    assert C.refine_stale_notes(_notes("ci"), it, d, "", ["mine.py"]) == _notes("ci")
    assert C.refine_stale_notes(_notes(), it, d, "", None) == _notes()


def test_a_new_empty_file_is_not_mistaken_for_an_absent_path(tmp_path):
    d = _tree(tmp_path)
    it = _item(path_snapshot(d, ["mine.py"]))
    (d / "new.txt").write_text("")  # empty: its entry is still `mode oid`, never ""
    (out,) = C.refine_stale_notes(_notes(), it, d, "", ["mine.py", "new.txt"])
    assert "new.txt" in out.why


def test_a_file_deleted_after_the_round_is_a_moved_path(tmp_path):
    """ "The round never saw it" and "it is deleted" are different (roborev standards)."""
    d = _tree(tmp_path)
    it = _item(path_snapshot(d, ["mine.py"]))
    (d / "other.py").unlink()  # the item deletes a file after the review
    (out,) = C.refine_stale_notes(_notes(), it, d, "", ["mine.py", "other.py"])
    assert "other.py" in out.why


def test_a_merge_temporary_is_not_named(tmp_path):
    """B-stale-mark-names-merge-temp-and-excluded-files: a git merge temporary (tracked
    nowhere) is not content the gate covered, so a stale note must not name it; a tracked
    file it did cover is still named."""
    from ddflow.services.gates import stale_why as SW
    from ddflow.services.gates.evidence import worktree_entries

    d = _tree(tmp_path)
    (d / "mine.py").write_text("2\n")  # a tracked file the gate covered changed
    (d / ".merge_file_4zU3jH").write_text("junk\n")  # untracked, tracked nowhere
    note = SW._what_differs(d, "HEAD", "clean", worktree_entries(d), "the working tree", None)
    assert "mine.py" in note
    assert ".merge_file_4zU3jH" not in note


def test_an_excluded_tracked_file_is_not_named(tmp_path):
    """B-stale-mark-names-merge-temp-and-excluded-files: a tracked file `[review].exclude_globs`
    leaves out of the review (a transcript) is not content the gate covered, so a stale note
    must not name it; the covered tracked file that moved is still named."""
    from ddflow.services.gates import stale_why as SW
    from ddflow.services.gates.evidence import worktree_entries

    d = _tree(tmp_path)
    (d / "run_transcript.json").write_text("a\n")  # matched by `*transcript*.json`, tracked
    _git(d, "add", "-A")
    _git(d, "commit", "-qm", "add a transcript")
    (d / "run_transcript.json").write_text("b\n")  # differs, but excluded from the review
    (d / "mine.py").write_text("2\n")  # a covered tracked file the gate changed
    note = SW._what_differs(d, "HEAD", "clean", worktree_entries(d), "the working tree", None)
    assert "mine.py" in note
    assert "run_transcript.json" not in note
