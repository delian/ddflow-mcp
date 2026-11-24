"""`ddflow tree` over the CLI: the views, the alias, JSON, and that a read writes nothing."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import run_cli


def _project(repo: Path) -> None:
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P1", "--title", "first")
    for tid, needs in (("A", ""), ("B", "A"), ("C", "B")):
        args = ["task", "add", tid, "--title", f"task {tid}", "--phase", "P1"]
        if needs:
            args += ["--needs", needs]
        else:
            args += ["--tags", "no-deps"]
        assert run_cli(repo, *args)[0] == 0
    run_cli(
        repo,
        "bug",
        "found",
        "--id",
        "B-x",
        "--summary",
        "it breaks",
        "--severity",
        "high",
        "--item",
        "B",
    )


def _events(repo: Path) -> int:
    return sum(
        len(p.read_text().splitlines()) for p in (repo / ".ddflow" / "events").glob("*.jsonl")
    )


def test_the_default_view_lists_the_phases(repo: Path) -> None:
    _project(repo)
    code, out, _ = run_cli(repo, "tree")
    assert code == 0 and out.startswith("P1  [phase]") and "open 4" in out


def test_a_phase_view_shows_tasks_blockers_and_the_bug_under_its_fix_task(repo: Path) -> None:
    _project(repo)
    _code, out, _ = run_cli(repo, "tree", "--phase", "P1")
    assert "A  [ready]" in out and "waits for A" in out and "waits for B" in out
    assert "B-x  [bug high]" in out


def test_up_down_critical_and_the_deps_alias(repo: Path) -> None:
    _project(repo)
    _code, up, _ = run_cli(repo, "tree", "--item", "C", "--up")
    assert up.index("C  [blocked]") < up.index("B  [blocked]") < up.index("A  [ready]")
    _code, down, _ = run_cli(repo, "deps", "--item", "A", "--down")
    assert "B  [blocked]" in down and "C  [blocked]" in down
    _code, crit, _ = run_cli(repo, "tree", "--critical")
    assert [ln.strip().split()[0] for ln in crit.splitlines()] == ["C", "B", "A"]


def test_json_and_mermaid(repo: Path) -> None:
    _project(repo)
    code, out, _ = run_cli(repo, "tree", "--item", "C", "--json")
    body = json.loads(out)
    assert (
        code == 0 and body["view"] == "item" and [r["id"] for r in body["rows"]] == ["C", "B", "A"]
    )
    _code, mer, _ = run_cli(repo, "tree", "--item", "C", "--mermaid")
    assert mer.startswith("graph TD") and "C --> B" in mer


def test_a_bug_id_shows_its_fix_tasks_tree_and_an_unknown_item_is_refused(repo: Path) -> None:
    _project(repo)
    _code, out, _ = run_cli(repo, "tree", "--item", "B-x")
    assert out.splitlines()[0].startswith("fix-B-x  [")
    code, _out, err = run_cli(repo, "tree", "--item", "NOPE")
    assert code == 1 and "no such item" in (err + _out)


def test_the_depth_knob_and_flag_bound_the_walk(repo: Path) -> None:
    _project(repo)
    _code, out, _ = run_cli(repo, "tree", "--item", "C", "--depth", "1")
    assert "more below" in out and "A  [" not in out
    run_cli(repo, "config", "tree.depth", "1")
    _code, knob, _ = run_cli(repo, "tree", "--item", "C")
    assert "more below" in knob


def test_reading_the_tree_writes_no_event(repo: Path) -> None:
    _project(repo)
    before = _events(repo)
    for argv in (
        ("tree",),
        ("tree", "--phase", "P1"),
        ("tree", "--item", "C"),
        ("deps", "--critical"),
    ):
        assert run_cli(repo, *argv)[0] == 0
    assert _events(repo) == before
