"""`read_only_rows`: a query on a SQLite file ddflow does not own (another tool's store).

The one way a module outside the index reads such a file, so sqlite3 keeps its importers:
tests/test_arch_deps.py fails a new one. What it promises is that the file is never changed
and that whatever cannot be read reads as no rows.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from ddflow.infra.docindex import read_only_rows, transcript_files
from ddflow.services import archdeps as A


def _db(path: Path) -> Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE part (id TEXT, n INTEGER)")
    con.execute("INSERT INTO part VALUES ('a', 1), ('b', 2)")
    con.commit()
    con.close()
    return path


def test_it_returns_the_matching_rows(tmp_path: Path) -> None:
    db = _db(tmp_path / "store.db")
    assert read_only_rows(db, "SELECT id FROM part WHERE n > ?", (1,)) == [("b",)]


def test_a_path_a_uri_would_misread_is_still_the_file(tmp_path: Path) -> None:
    db = _db(tmp_path / "a?b#c.db")
    assert read_only_rows(db, "SELECT count(*) FROM part") == [(2,)]


def test_a_missing_file_is_no_rows_and_is_not_created(tmp_path: Path) -> None:
    db = tmp_path / "absent.db"
    assert read_only_rows(db, "SELECT 1") == []
    assert not db.exists()


def test_a_file_that_is_not_a_database_is_no_rows(tmp_path: Path) -> None:
    db = tmp_path / "notes.db"
    db.write_text("this is not sqlite, and long enough to read a header from\n" * 40)
    assert read_only_rows(db, "SELECT * FROM part") == []


def test_error_signaling_distinguishes_unavailable_from_a_successful_empty_result(tmp_path):
    db = _db(tmp_path / "store.db")
    assert read_only_rows(db, "SELECT id FROM part WHERE n > 2", none_on_error=True) == []
    assert read_only_rows(db, "SELECT * FROM absent_table", none_on_error=True) is None
    assert read_only_rows(db, "SELECT * FROM absent_table") == []  # old callers unchanged


def test_a_wrong_schema_is_no_rows(tmp_path: Path) -> None:
    db = _db(tmp_path / "store.db")
    assert read_only_rows(db, "SELECT * FROM absent_table") == []


def test_a_path_that_cannot_be_resolved_is_no_rows(tmp_path: Path) -> None:
    loop = tmp_path / "loop.db"
    loop.symlink_to(loop)
    assert read_only_rows(loop, "SELECT 1") == []


def test_transcript_files_excludes_links_escaping_root_but_keeps_local_aliases(
    tmp_path: Path,
) -> None:
    root = tmp_path / "projects"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    inside = root / "inside.jsonl"
    outside_file = outside / "external.jsonl"
    inside.write_text("{}")
    outside_file.write_text('{"not": "proof"}')
    local_alias = root / "local-alias.jsonl"
    local_alias.symlink_to(inside)
    escaping_alias = root / "escaping.jsonl"
    escaping_alias.symlink_to(outside_file)
    (root / "dangling.jsonl").symlink_to(root / "missing.jsonl")
    (root / "directory.jsonl").mkdir()

    found = transcript_files([root], 0.0)

    assert {path.name for path in found} == {"inside.jsonl", "local-alias.jsonl"}
    assert set(found) == {inside, local_alias}
    assert all(path.is_file() for path in found)
    assert escaping_alias not in found
    assert (root / "dangling.jsonl") not in found


def test_a_symlink_changed_during_discovery_cannot_escape_its_root(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    inside = root / "inside.jsonl"
    inside.write_text("{}\n", encoding="utf-8")
    outside = tmp_path / "forged.jsonl"
    outside.write_text('{"forged": true}\n', encoding="utf-8")
    alias = root / "alias.jsonl"
    alias.symlink_to(inside)
    original_stat = Path.stat

    def switch_before_return(path, *args, **kwargs):
        if path == alias:
            alias.unlink()
            alias.symlink_to(outside)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", switch_before_return)
    found = transcript_files([root], 0.0)

    assert inside in found
    assert all(path.resolve().is_relative_to(root.resolve()) for path in found)


def test_a_write_is_refused_and_the_file_keeps_its_rows(tmp_path: Path) -> None:
    db = _db(tmp_path / "store.db")
    assert read_only_rows(db, "DELETE FROM part") == []
    assert read_only_rows(db, "SELECT count(*) FROM part") == [(2,)]


def test_the_approvals_harness_reaches_kilo_through_it_not_through_sqlite3() -> None:
    root = Path(__file__).resolve().parents[1]
    sqlite = next(f for f in A.scan(root).families if f.family == "sqlite3")
    assert "ddflow.services.approvals.harness" not in sqlite.importers
