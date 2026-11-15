"""Shared fixtures and helpers of the baseline-red gate tests (split from test_gate_baseline_red.py)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

ID = "tests/test_x.py::test_a"


def _project(repo: Path, *, base_healthy: bool = False) -> None:
    """A fake pytest that fails ``test_a`` unless the file `healthy` exists. With
    ``base_healthy`` the committed base has it."""
    run_cli(repo, "init")
    if base_healthy:
        (repo / "healthy").write_text("")
    (repo / "bin").mkdir()
    (repo / "tests").mkdir()
    (repo / "tests" / "test_x.py").write_text("def test_a():\n    pass\n")
    script = repo / "bin" / "pytest"
    script.write_text(
        "#!/bin/sh\n"
        'if [ -e "$(dirname "$0")/../healthy" ]; then echo "1 passed in 0.1s"; exit 0; fi\n'
        "printf '____ test_a ____\\nE assert 1 == 2\\n=== short test summary info ===\\n"
        f"FAILED {ID} - assert 1 == 2\\n1 failed in 0.1s\\n'; exit 1\n"
    )
    script.chmod(0o755)
    (repo / ".ddflow" / "gates.toml").write_text(
        '[gate.unit_tests]\ncommand = "./bin/pytest -q tests/"\ncwd = "repo"\n'
    )
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "project"], check=True)
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "a.py")
    run_cli(repo, "claim", "T1", "--no-worktree", agent="worker")


NEW = "tests/test_x.py::test_only_on_the_branch"


def _measure(repo: Path, ids: list[str], run, ttl_s: int = 0) -> tuple[str, str, dict]:
    """`gate_baseline.apply` over a failed unit_tests run listing ``ids``, ``run`` on the base."""
    from ddflow.api import gate_baseline as GB
    from ddflow.services.gates.defs import GateDef

    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_cache_ttl_s=ttl_s, baseline_red_auto="on"))
    ev: dict = {"failed_tests": list(ids)}
    gdef = GateDef(id="unit_tests", command="pytest -q tests/")
    it = SimpleNamespace(id="T1", base="main")
    outcome, why = GB.apply(repo, cfg, "worker", it, "unit_tests", gdef, "failed", ev, run, False)
    return outcome, why, ev


def _sha(repo: Path, ref: str = "HEAD") -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", ref], capture_output=True, text=True, check=True
    ).stdout.strip()
