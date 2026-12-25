"""A temp root inside the project does not make a test's folder part of the project (B5255e1e141).

A lane keeps its temp files in `.ddflow/local/tmp/<lane>`, inside the repository. The suite tells git
not to look above the temp root, but knew only `TMPDIR`: with `PYTEST_DEBUG_TEMPROOT` alone pointing
there, some 27 tests that need a folder outside any repository failed every time.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROBE = """
import os, sys
sys.path[:0] = [{tests!r}, {root!r}]  # the repository root has a conftest of its own
import conftest
print(os.environ["GIT_CEILING_DIRECTORIES"])
"""


@pytest.mark.parametrize(
    "names", [("TMPDIR",), ("PYTEST_DEBUG_TEMPROOT",), ("TMPDIR", "PYTEST_DEBUG_TEMPROOT")]
)
def test_git_finds_no_repository_above_either_temp_root(tmp_path, names):
    outer = tmp_path / "project"
    # none of the caller's git variables: with GIT_DIR (a hook sets it) git looks for no repository
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("TMPDIR", "PYTEST_DEBUG_TEMPROOT") and not k.startswith("GIT_")
    }
    subprocess.run(["git", "init", "-q", str(outer)], check=True, env=env)
    for name in names:
        root = outer / name.lower()
        (root / "case").mkdir(parents=True)
        env[name] = str(root)
    probe = PROBE.format(root=str(ROOT), tests=str(ROOT / "tests"))
    said = subprocess.run(
        [sys.executable, "-c", probe], env=env, capture_output=True, text=True, cwd=ROOT
    )
    assert said.returncode == 0, said.stderr
    env["GIT_CEILING_DIRECTORIES"] = said.stdout.strip().splitlines()[-1]
    for name in names:
        case = Path(env[name]) / "case"
        found = subprocess.run(
            ["git", "-C", str(case), "rev-parse", "--show-toplevel"],
            env=env,
            capture_output=True,
            text=True,
        )
        assert found.returncode != 0, f"{name}: {found.stdout}"
