"""`ddflow similar` accepts a `--floor` override (B76826fc2be), mirroring `ddflow dupes`."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli


def _similar(repo, *args):
    return run_cli(repo, "--json", "similar", *args)


def test_a_low_floor_surfaces_a_near_miss_the_default_floor_hid(repo):
    run_cli(repo, "init")
    run_cli(repo, "config", "dedupe.show_floor", "0.5")  # raise the default above the hit
    code, _o, err = run_cli(
        repo, "task", "add", "GV-complexity-score", "--title",
        "One deterministic complexity score per task",
    )  # fmt: skip
    assert code == 0, err
    q = "complexity score estimate"  # scores ~0.45: below the 0.5 floor just set
    code, out, err = _similar(repo, q, "--kind", "task")
    assert code == 0, err  # the default now shows it explicitly as a below-floor near miss
    near = json.loads(out)
    row = next(r for r in near if r["id"] == "GV-complexity-score")
    assert row["score"] < 0.5
    assert "below the limit, check by eye; use --floor" in row["flags"]
    code, out, err = _similar(repo, q, "--kind", "task", "--floor", "0")
    assert code == 0, err  # --floor 0 surfaces it as an ordinary candidate instead
    rows = json.loads(out)
    row = next(r for r in rows if r["id"] == "GV-complexity-score")
    assert all("below the limit" not in flag for flag in row["flags"])
