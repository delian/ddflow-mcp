"""RG-gitattributes-check: a path with two merge attributes is flagged; the committed file has one."""

from __future__ import annotations

import os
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
    out = subprocess.run(
        ["git", "-C", str(ROOT), "check-attr", "merge", "README.md"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.strip().endswith("pinsregen")  # the survivor is the pin driver, not merge=text


def test_same_line_and_tab_separated_duplicates_are_flagged(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path, "a.md merge=text merge=pinsregen\nb.md\tmerge=text\nb.md\tmerge=pinsregen\n"
    )
    found = MD.duplicate_merge_attributes(repo)
    assert len(found) == 2
    assert any(f.startswith("a.md ") for f in found) and any(f.startswith("b.md ") for f in found)


def test_check_attributes_names_the_missing_driver_config_and_attribute(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "README.md merge=pinsregen\n")
    (repo / ".ddflow").mkdir()
    (repo / ".ddflow" / "pins.toml").write_text(
        '[[pin]]\nname = "r"\nfiles = ["README.md"]\ncheck = ["true"]\nregen = ["true"]\n'
    )
    cfg = Config.load(repo)
    # an isolated config: a user-level merge.pinsregen.driver must not mask the gap
    iso = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    old = {k: os.environ.get(k) for k in iso}
    os.environ.update(iso)
    try:
        assert MD.duplicate_merge_attributes(repo) == []
        found = MD.check_attributes(repo, cfg)
        assert any("merge.pinsregen.driver" in f for f in found), found
        MD.PM.install(repo, cfg, line=lambda a, **_: f"echo {a} %A")
        assert MD.check_attributes(repo, cfg) == []
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_a_pin_file_without_the_driver_attribute_is_flagged(tmp_path: Path) -> None:
    repo = _repo(tmp_path, "other.md merge=union\n")
    (repo / ".ddflow").mkdir()
    (repo / ".ddflow" / "pins.toml").write_text(
        '[[pin]]\nname = "r"\nfiles = ["README.md"]\ncheck = ["true"]\nregen = ["true"]\n'
    )
    found = MD.check_attributes(repo, Config.load(repo))
    assert any("no merge=pinsregen attribute for README.md" in f for f in found), found
