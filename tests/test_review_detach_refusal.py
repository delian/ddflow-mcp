"""B48e878f20c: `ddflow review --detach` printed only the log path; a review that REFUSED at once
(the round budget spent, a forced round needing an approval) left its refusal only in the job log
and the launcher exited 0, so it looked as if the review had started. The launcher now watches the
detached run for a short, bounded moment: an early refusal is printed with its exit code."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import run_cli
from test_review_detach import _setup

pytestmark = pytest.mark.skipif(
    os.name != "posix" or not Path("/proc").exists(), reason="setsid and /proc are Linux"
)


def _launch(repo: Path, *extra: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    env.pop("DDFLOW_AGENT", None)
    return subprocess.run(
        [sys.executable, "-m", "ddflow", "--repo", str(repo), "review", "T1", "--gate",
         "critic", "--branch", "feat", "--detach", *extra],
        capture_output=True, text=True, env=env, timeout=120,
    )  # fmt: skip


def _spend_the_budget(repo: Path) -> None:
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text().replace("max_rounds = 0", "max_rounds = 1"))
    code, out, err = run_cli(repo, "review", "T1", "--gate", "critic", "--branch", "feat")
    assert code == 0, (out, err)


def test_a_detached_review_that_refuses_at_once_says_so_and_exits_non_zero(repo, tmp_path):
    _setup(repo, tmp_path)
    _spend_the_budget(repo)
    p = _launch(repo)
    assert p.returncode != 0, (p.stdout, p.stderr)
    assert "review rounds" in p.stderr and "max_rounds" in p.stderr, p.stderr
    assert ".ddflow/local/jobs/" in p.stderr  # where the full log is


def test_a_detached_review_that_starts_still_returns_at_once(repo, tmp_path):
    _setup(repo, tmp_path)
    (tmp_path / "slow").write_text("30")
    p = _launch(repo)
    assert p.returncode == 0, (p.stdout, p.stderr)
    assert "review detached as process group" in p.stdout
    pid = int(p.stdout.split("process group ", 1)[1].split(";", 1)[0])
    os.killpg(pid, 15)
