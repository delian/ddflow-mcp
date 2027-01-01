"""A gate's finished result survives a newer ddflow arriving while its command ran
(B-ci-result-lost-on-version-bump-mid-run).

The refused writer is the `ddflow gate run` process: it holds the code it started with, and the log
guard rightly refuses it once the log is stamped by a newer minor. The result is kept in a local
file, and a fresh process of the newer ddflow records it. The guard is not changed.

Each test runs ddflow from a COPY of the package, which the gate's own command raises.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest
from _templates import installed_project

from ddflow.adapters import env as ENV
from ddflow.adapters import proc
from ddflow.infra.log import EventLog

ROOT = Path(__file__).resolve().parents[1]


def _copy(tmp_path: Path) -> Path:
    """A source tree of its own, so that raising its version touches nothing else."""
    copy = tmp_path / "copy"
    skip = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(ROOT / "ddflow", copy / "ddflow", ignore=skip)
    shutil.copy(ROOT / "pyproject.toml", copy / "pyproject.toml")
    return copy


def _ddflow(copy: Path, repo: Path, *argv: str) -> tuple[int, str]:
    child = {**ENV.SystemEnv().snapshot(), "PYTHONPATH": str(copy), "DDFLOW_AGENT": "lane"}
    p = proc.run(
        [sys.executable, "-P", "-m", "ddflow", "--repo", str(repo), *argv],
        env=child, cwd=repo, capture_output=True, text=True, timeout=600,
    )  # fmt: skip
    return p.returncode, p.stdout + p.stderr


def _project(repo: Path, copy: Path, version: str) -> None:
    """A gate whose command counts its runs, raises the copy to ``version`` and lets that newer
    ddflow write to the log, as a merge of main does under a running lane."""
    installed_project(repo)
    (repo / ".ddflow" / "config.toml").write_text(
        '[worktree]\nenabled = false\n[gate.unit_tests]\ncommand = "sh .gate.sh"\n'
    )
    newer = f"PYTHONPATH={copy} {sys.executable} -P -m ddflow --repo {repo} --agent newer"
    (repo / ".gate.sh").write_text(
        "echo ran >> ran.log\n"
        f"sed -i 's/^__version__ = .*/__version__ = \"{version}\"/' {copy}/ddflow/__init__.py\n"
        f"DDFLOW_RUNNING_GATE= {newer} session note --text newer >newer.log 2>&1\n"
    )
    (repo / ".gitignore").write_text("*.log\n")
    proc.run(["git", "-C", str(repo), "add", "-A"], check=True)
    proc.run(["git", "-C", str(repo), "commit", "-qm", "gate"], check=True)
    code, said = _ddflow(copy, repo, "task", "add", "T1", "--title", "t", "--globs", "*.py")
    assert code == 0, said


def _outcomes(repo: Path) -> list:
    return [
        e
        for e in EventLog(repo, "reader").read_all()
        if e.kind.startswith("gate.") and e.kind != "gate.started" and e.subject == "T1"
    ]


@pytest.mark.parametrize("version", ["99.0.0", "0.99.0"])
def test_a_newer_ddflow_arriving_mid_run_still_records_the_result_once(repo, tmp_path, version):
    copy = _copy(tmp_path)
    _project(repo, copy, version)

    code, said = _ddflow(copy, repo, "gate", "run", "T1", "unit_tests")

    assert (repo / "newer.log").read_text(), "the newer ddflow wrote nothing"
    assert code == 0, said
    (done,) = _outcomes(repo)
    assert done.kind == "gate.passed" and done.data["gate"] == "unit_tests", done
    assert (repo / "ran.log").read_text() == "ran\n"  # the command was not run again
    assert not list((repo / ".ddflow" / "local" / "handover").glob("*.json"))
