"""An apply asks git for a file's id when the file changed, not after every step (B5ec4e53701).

A run records what it has written so far with each step, for the case that it is interrupted. Most of
some 1200 steps only acknowledge a feature; hashing every file after each of them started about 4900 git
processes and took half a minute on a tiny project.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from _upgrade_apply_support import go

from ddflow.infra.log import EventLog
from ddflow.services import upgrade_written as UW


def _hashed(monkeypatch) -> list[str]:
    """The files git is asked to hash from here on."""
    asked: list[str] = []
    real = UW._stored_id
    monkeypatch.setattr(UW, "_stored_id", lambda repo, rel: asked.append(rel) or real(repo, rel))
    return asked


def test_a_step_that_writes_nothing_hashes_nothing(old: Path, monkeypatch) -> None:
    asked = _hashed(monkeypatch)
    out = go(old, None, config_changes="agent")
    steps = [e for e in EventLog(old, "x").read_all() if e.data.get("status") == "step"]
    assert out["applied"] > 1 and len(steps) > 100, out["text"]
    most = max(asked.count(rel) for rel in asked)
    # a few steps do rewrite one file: that is all that may be hashed again
    assert most <= len(steps) // 20, (
        f"{most} times for one file in {len(steps)} steps, {len(asked)} in all"
    )


def test_every_step_still_records_what_was_written_so_far(old: Path, monkeypatch) -> None:
    """The remembered ids are the ones a fresh look gives, at every step."""
    real, seen = UW.written, []

    def both(repo, before, *known):
        got = real(repo, before, *known)
        assert got == real(repo, before)
        seen.append(len(got))
        return got

    monkeypatch.setattr(UW, "written", both)
    assert go(old, "hooks")["exit"] == 0
    assert seen[-1] > 0


def test_an_edit_that_keeps_size_and_time_is_seen(repo: Path) -> None:
    path, known = repo / "f.txt", {}
    path.write_text("old\n")
    first = UW.digests(repo, [path], known)
    at = path.stat()
    path.write_text("new\n")
    os.utime(path, ns=(at.st_atime_ns, at.st_mtime_ns))
    second = UW.digests(repo, [path], known)
    assert second != first and second == UW.digests(repo, [path])
    path.unlink()
    assert UW.digests(repo, [path], known) == {"f.txt": None}


@pytest.mark.parametrize("rules", [".gitattributes", "sub/.gitattributes"])
def test_a_new_git_attribute_is_seen_though_the_file_stays_the_same(repo: Path, rules) -> None:
    path, known = repo / "sub" / "f.txt", {}
    path.parent.mkdir()
    path.write_bytes(b"a\r\n")
    first = UW.digests(repo, [path], known)
    (repo / rules).write_text("*.txt text\n")
    second = UW.digests(repo, [path], known)
    assert second != first and second == UW.digests(repo, [path])
