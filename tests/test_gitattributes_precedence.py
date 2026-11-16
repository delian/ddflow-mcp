"""RG-gitattributes-check: a path with two merge attributes is flagged; the committed file has one."""

from __future__ import annotations

import subprocess
from pathlib import Path

from ddflow.config import Config
from ddflow.services import mergedrivers as MD

ROOT = Path(__file__).resolve().parent.parent


def _repo(tmp_path: Path, attrs: str) -> Path:
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    (tmp_path / ".gitattributes").write_text(attrs)
    return tmp_path


def test_double_merge_attribute_flagged(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path, "README.md merge=text\nREADME.md merge=pinsregen\nx.json merge=pinsregen\n"
    )
    found = MD.duplicate_merge_attributes(repo)
    assert len(found) == 1 and "README.md" in found[0] and "merge=text" in found[0]
    assert "line 2" in found[0] or "lines 1, 2" in found[0]


def test_single_and_other_attributes_are_not_flagged(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "README.md merge=pinsregen\nREADME.md linguist-generated\n# c\n")
    assert MD.duplicate_merge_attributes(repo) == []
    assert MD.duplicate_merge_attributes(tmp_path / "nowhere") == []


def test_the_last_line_wins_in_git(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "README.md merge=text\nREADME.md merge=pinsregen\n")
    out = subprocess.run(
        ["git", "-C", str(repo), "check-attr", "merge", "README.md"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.strip().endswith("pinsregen")


def test_this_repos_gitattributes_has_one_merge_attribute_per_path() -> None:
    assert MD.duplicate_merge_attributes(ROOT) == []


def test_check_attributes_names_missing_driver_config(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "README.md merge=text\nREADME.md merge=pinsregen\n")
    found = MD.check_attributes(repo, Config())
    assert any("README.md" in f for f in found)
