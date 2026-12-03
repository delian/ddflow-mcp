"""Bounded regular-file reads retain adapter ownership and explicit limits."""

import os
import sqlite3
from contextlib import closing

import pytest

from ddflow.adapters import fs
from ddflow.infra.docindex import is_sqlite_file, read_transcript_bytes


def test_bounded_read_and_metadata_generation(tmp_path):
    path = tmp_path / "transcript.jsonl"
    body = b"0123456789abcdef"
    path.write_bytes(body)

    assert fs.read_regular_file_nofollow(path, strict=True, max_bytes=4) == b"0123"
    assert fs.read_regular_file_nofollow(path) == body
    info = path.stat()
    assert fs.file_generation(path) == (info.st_mtime_ns, info.st_size, info.st_ctime_ns)

    missing = tmp_path / "missing.jsonl"
    with pytest.raises(FileNotFoundError):
        fs.read_regular_file_nofollow(missing, strict=True)
    assert fs.read_regular_file_nofollow(missing) is None
    assert fs.file_generation(missing) == (-1, -1, -1)
    with pytest.raises(ValueError, match="nonnegative"):
        fs.read_regular_file_nofollow(path, max_bytes=-1)


@pytest.mark.skipif(os.name != "posix", reason="POSIX FIFO semantics are required")
@pytest.mark.timeout(1)
def test_a_fifo_or_symlink_is_not_read(tmp_path):
    fifo = tmp_path / "answer.jsonl"
    os.mkfifo(fifo)
    assert fs.read_regular_file_nofollow(fifo) is None
    with pytest.raises(PermissionError):
        fs.read_regular_file_nofollow(fifo, strict=True)

    target = tmp_path / "target.jsonl"
    target.write_text("{}", encoding="utf-8")
    alias = tmp_path / "alias.jsonl"
    alias.symlink_to(target)
    assert fs.read_regular_file_nofollow(alias) is None
    with pytest.raises(OSError):
        fs.read_regular_file_nofollow(alias, strict=True)


def test_sqlite_signature_reads_only_its_prefix(tmp_path):
    path = tmp_path / "real.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE part (id TEXT PRIMARY KEY)")

    assert is_sqlite_file(path) is True
    assert read_transcript_bytes(path, (path.parent,), max_bytes=16) == b"SQLite format 3\x00"
    assert is_sqlite_file(tmp_path / "missing.db") is False
