"""The path variants (WP-path-variants): directly-follows, variants, overlap, superseded."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import run_cli
from lanes_fixture import T0, Log

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.metrics.facts import collect
from ddflow.services.metrics.path_variants import (
    build,
    directly_follows,
    out_of_order,
    superseded_passes,
    variants,
)
from ddflow.services.metrics.providers import Context


def ctx_of(log: Log) -> Context:
    state = fold(list(log.events), strict=False)
    facts = collect(log.events, state, now=T0 + 10_000, cfg=Config())
    return Context(facts=facts, cfg=Config(), now=T0 + 10_000, phase="", since=None)


def seeded() -> Log:
    log = Log()
    log.add("phase.added", "P1", "lead", T0 - 2000, title="p1", body="")
    for tid in ("A", "B"):
        log.add("task.added", tid, "lead", T0 - 1000, title=tid, body="", parent="P1")
        log.claim("a1", tid, T0, "f.py")
    # A: research -> rubber_duck -> critic -> merge (canonical)
    log.add("gate.passed", "A", "a1", T0 + 100, gate="research", by="a1")
    log.add(
        "gate.passed", "A", "a1", T0 + 300, gate="rubber_duck", by="r1", evidence={"tree_sha": "t1"}
    )
    log.add("gate.passed", "A", "a1", T0 + 400, gate="critic", by="r2", evidence={"tree_sha": "t1"})
    log.complete("a1", "A", T0 + 500)
    log.release("a1", "A", T0 + 501)
    # B: critic BEFORE rubber_duck (out of order), then a superseded pass
    log.add("gate.passed", "B", "a1", T0 + 150, gate="critic", by="r1", evidence={"tree_sha": "t2"})
    log.add(
        "gate.passed", "B", "a1", T0 + 200, gate="rubber_duck", by="r2", evidence={"tree_sha": "t3"}
    )
    log.complete("a1", "B", T0 + 400)
    log.release("a1", "B", T0 + 401)
    return log


def test_directly_follows_counts_a_gate_pair_and_its_gap(log=None):
    row = {(r["a"], r["b"]): r for r in directly_follows(ctx_of(seeded()))}
    assert row[("rubber_duck", "critic")] == {
        "a": "rubber_duck",
        "b": "critic",
        "n": 1,
        "median_gap_s": 100,
    }
    assert row[("critic", "rubber_duck")]["n"] == 1
    assert row[("critic", "rubber_duck")]["median_gap_s"] == 50
    assert row[("research", "rubber_duck")]["median_gap_s"] == 200


def test_a_gate_run_before_an_earlier_canonical_step_is_out_of_order():
    ooo = out_of_order(ctx_of(seeded()))
    assert any(
        r["item"] == "B" and r["gate"] == "critic" for r in ooo
    )  # critic ran before rubber_duck
    assert not any(r["item"] == "A" for r in ooo)


def test_a_merged_lane_that_started_earlier_is_not_a_later_prerequisite():
    # rules@+1 and research@+10 are ONE merged lane; critic@+5 ran after that lane had already
    # started (rules), so it did not run ahead of it -- only a lane, not a gate, is a step.
    log = Log()
    log.add("phase.added", "P1", "lead", T0 - 2000, title="p1", body="")
    log.add("task.added", "A", "lead", T0 - 1000, title="A", body="", parent="P1")
    log.claim("a1", "A", T0, "f.py")
    log.add("gate.passed", "A", "a1", T0 + 1, gate="rules", by="a1")
    log.add("gate.passed", "A", "a1", T0 + 5, gate="critic", by="r1")
    log.add("gate.passed", "A", "a1", T0 + 10, gate="research", by="a1")
    ooo = out_of_order(ctx_of(log))
    assert not any(r["gate"] == "critic" for r in ooo)


def test_a_pass_superseded_by_a_later_tree_change_is_listed():
    # B's critic passed on tree t2; rubber_duck then ran on t3, so the critic pass is
    # superseded (the tree changed after it). A's rubber_duck/critic share t1, so neither is.
    superseded = superseded_passes(ctx_of(seeded()))
    assert any(r["item"] == "B" and r["gate"] == "critic" for r in superseded)
    assert not any(r["item"] == "A" for r in superseded)


def test_build_names_the_cli_and_mcp_next_call():
    out = build(ctx_of(seeded()))
    assert out["next"]["cli"] == "ddflow paths"
    assert out["next"]["mcp"] == "ddflow_paths"
    assert out["variants"] and out["directly_follows"]


def test_overlap_is_union_versus_sum_and_marks_too_few_samples_unavailable():
    log = Log()
    log.add("phase.added", "P1", "lead", T0 - 2000, title="p1", body="")
    log.add("task.added", "A", "lead", T0 - 1000, title="A", body="", parent="P1")
    log.claim("a1", "A", T0, "f.py")
    log.add("gate.passed", "A", "a1", T0 + 100, gate="research", by="a1")
    log.add(
        "gate.passed",
        "A",
        "a1",
        T0 + 300,
        gate="rubber_duck",
        by="r1",
        evidence={"tree_sha": "t1", "elapsed_s": 60},
    )
    log.complete("a1", "A", T0 + 500)
    log.release("a1", "A", T0 + 501)
    ov = build(ctx_of(log))["overlap"]
    assert ov["sum_s"] > 0  # process time ran (60s)
    assert ov["unavailable"] is True  # one completed item < min_samples (10)
    assert ov["burst_share"] is None  # not asserted as a number while unavailable
    assert ov["saved_s"] >= 0
    assert ov["union_s"] <= ov["sum_s"]


def test_variants_collapse_consecutive_reruns_into_one_step():
    # A's sequence research -> rubber_duck -> critic; B's critic -> rubber_duck.
    seen = variants(ctx_of(seeded()))
    a = next(v for v in seen if v["sequence"] == ["research", "rubber_duck", "critic"])
    b = next(v for v in seen if v["sequence"] == ["critic", "rubber_duck"])
    assert a["n"] == 1 and b["n"] == 1


def test_text_renders_the_unavailable_overlap_without_a_burst_share():
    from ddflow.services.metrics.path_variants import text

    out = text(build(ctx_of(seeded())))
    assert "workflow-path variants" in out
    assert "burst overlap: not enough data (unavailable, not zero)" in out
    assert "superseded passes:" in out and "out-of-order runs:" in out
    assert "next: ddflow paths  |  ddflow_paths" in out


def test_paths_text_keeps_every_variant_present_in_the_data_B00a8ac2c76():
    """B00a8ac2c76: full or explicitly raised limits must not stop at eight rows."""
    from ddflow.services.metrics.path_variants import text

    out = text(
        {
            "directly_follows": [],
            "variants": [{"sequence": [f"variant-{i}"], "n": 1} for i in range(9)],
            "overlap": {"unavailable": True},
            "superseded_passes": [],
            "out_of_order": [],
            "next": {"cli": "ddflow paths", "mcp": "ddflow_paths"},
        }
    )

    for i in range(9):
        assert f"  variant-{i}: 1" in out


def _write_path_outcomes(repo, *, mixed_variants: bool = False) -> None:
    run_cli(repo, "init")
    log = EventLog(repo, "agent-test")
    for item in ("cliexec-a", "cliexec-b", "unrelated"):
        log.append("task.added", item, {"title": item, "body": "", "globs": ["f.py"]})
        gates = (
            ("research", f"{item}-one"),
            ("rubber_duck", f"{item}-two"),
            ("critic", f"{item}-two"),
        )
        if mixed_variants and item == "cliexec-b":
            gates = (gates[0], gates[2], gates[1])
        for gate, tree in gates:
            log.append(
                "gate.passed",
                item,
                {"gate": gate, "by": "reviewer", "evidence": {"tree_sha": tree}},
            )


def test_paths_mcp_match_limit_and_cursor_are_bounded_B8fed1210dc(repo, monkeypatch):
    """B8fed1210dc: paths must filter items and page inside the MCP result budget."""
    _write_path_outcomes(repo)
    monkeypatch.setenv("DDFLOW_OUTPUT_MAX_CHARS", "2000")

    from ddflow.surfaces.mcp import Server

    response = Server(repo, agent="agent-test").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_view",
                "arguments": {"action": "paths", "match": "cliexec", "limit": 1},
            },
        }
    )["result"]
    assert not response.get("isError"), response
    assert sum(len(part["text"]) for part in response["content"]) <= 4000
    body = json.loads(response["content"][0]["text"])
    metrics = body["metrics"]

    assert len(metrics["directly_follows"]) == 1
    assert metrics["directly_follows"][0]["n"] == 2  # the third, unmatched item is excluded
    assert all(row["item"].startswith("cliexec-") for row in metrics["superseded_passes"])
    assert body["truncated"]["lists"]["directly_follows"] == 2
    assert body["next"]["cursor_cli"] == "ddflow paths --match cliexec --limit 1 --cursor 1"
    assert body["next"]["cursor_mcp"] == "ddflow_paths match=cliexec limit=1 cursor=1"


def test_paths_cli_limit_and_cursor_rerender_the_selected_rows_B3eb0a6d29c(repo):
    """B3eb0a6d29c: human pages must use the same sliced rows as JSON pages."""
    _write_path_outcomes(repo, mixed_variants=True)

    code, first, err = run_cli(repo, "paths", "--match", "cliexec", "--limit", "1")
    assert code == 0, err
    assert "  critic -> rubber_duck: 1 (median gap" in first
    assert "  research -> critic: 1 (median gap" not in first

    code, second, err = run_cli(
        repo, "paths", "--match", "cliexec", "--limit", "1", "--cursor", "1"
    )
    assert code == 0, err
    assert "  research -> critic: 1 (median gap" in second
    assert "  critic -> rubber_duck: 1 (median gap" not in second


def test_paths_match_that_looks_like_limit_does_not_break_cap_tokens_B061b32fed0(repo):
    """B061b32fed0: arbitrary match text is data, never another cap option."""
    _write_path_outcomes(repo)

    for argv in (
        ("paths", "--json", "--match=--limit"),
        ("paths", "--json", "--match=--limit", "--limit", "1"),
    ):
        code, out, err = run_cli(repo, *argv)
        assert code == 2, (out, err)  # no item id contains the literal text '--limit'
        body = json.loads(out)  # the original unrecognized-flag path emits no JSON
        assert body["match"] == "--limit" and body["metrics"]["variants"] == []


def test_paths_human_renderer_accepts_oversized_cut_markers_B49f0e26136(repo, monkeypatch):
    """B49f0e26136: clipped metrics rows remain renderable within max_chars."""
    _write_path_outcomes(repo)
    log = EventLog(repo, "agent-test")
    for i in range(100):
        log.append(
            "gate.passed",
            "cliexec-a",
            {"gate": "research" if i % 2 == 0 else "rules", "by": "reviewer", "evidence": {}},
        )
    monkeypatch.setenv("DDFLOW_OUTPUT_MAX_CHARS", "400")

    code, out, err = run_cli(repo, "paths", "--match", "cliexec-a", "--limit", "1")

    assert code == 0, err
    assert len(out) < 2000
    assert "too large for [output].max_chars" in out
