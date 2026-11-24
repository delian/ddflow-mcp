"""`ddflow ci run --list-guards` prints the guard tier (GM-guard-tier)."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import run_cli


def test_list_guards_prints_the_tier_its_cost_and_what_was_left_out(repo: Path) -> None:
    run_cli(repo, "init")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_marked.py").write_text("ALWAYS = True\ndef test_a():\n    pass\n")
    code, out, _ = run_cli(repo, "ci", "run", "--list-guards")
    assert code == 0
    assert "guard tier: 1 test file(s)" in out
    assert "tests/test_marked.py" in out and "declares ALWAYS = True" in out
    code, out, _ = run_cli(repo, "--json", "ci", "run", "--list-guards")
    body = json.loads(out)
    assert body["tier"][0]["path"] == "tests/test_marked.py" and body["excluded"] == []
