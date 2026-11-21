"""DG-repo-hint-no-such-item: `no such item` says which repo ddflow looked in and names `--repo`.

The repo comes from the current directory, so an item of another repo (a recovery lane
standing in /tmp) read as missing with nothing saying where ddflow had looked.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

ROOT = Path(__file__).resolve().parents[1]


def _ddflow(cwd: Path, *argv: str) -> tuple[int, str]:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    p = subprocess.run(
        [sys.executable, "-m", "ddflow", *argv],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd),
        timeout=120,
    )
    return p.returncode, p.stdout + p.stderr


def test_no_such_item_names_the_repo_when_asked_from_elsewhere(repo, tmp_path):
    run_cli(repo, "init")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for argv in (("gate", "status", "NOPE"), ("show", "NOPE"), ("block", "NOPE", "--reason", "x")):
        code, text = _ddflow(elsewhere, "--repo", str(repo), *argv)
        assert code != 0, argv
        assert "NOPE" in text, (argv, text)
        assert str(Path(repo).resolve()) in text, (argv, text)
        assert "--repo <path>" in text, (argv, text)


def test_a_typo_inside_the_project_keeps_the_short_answer(repo):
    run_cli(repo, "init")
    for argv in (("gate", "status", "NOPE"), ("show", "NOPE")):
        code, out, err = run_cli(repo, *argv)
        text = out + err
        assert code != 0 and "--repo" not in text, (argv, text)
        assert str(Path(repo).resolve()) not in text, (argv, text)
        assert text.strip().startswith("no such item") and "\n" not in text.strip(), (argv, text)


def test_no_such_item_outside_any_project_says_there_is_no_project_there(tmp_path):
    code, text = _ddflow(tmp_path, "gate", "status", "NOPE")
    assert code != 0
    assert str(tmp_path.resolve()) in text, text
    assert "--repo <path>" in text, text
