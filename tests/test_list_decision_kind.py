"""B7e7ba7f86b: generic ``list decision`` reuses the canonical decision list contract."""

from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli


def _seed_decision(repo) -> None:
    code, out, err = run_cli(repo, "init")
    assert code == 0, (out, err)
    code, out, err = run_cli(
        repo,
        "decision",
        "add",
        "--id",
        "D-list-kind",
        "--title",
        "Generic list reuses decision list",
        "--decision",
        "One declared command owns the result contract.",
    )
    assert code == 0, (out, err)


def test_decision_list_declaration_keeps_its_public_call_protocol() -> None:
    """The alias must not replace the existing tool or its one-call result projection."""
    from ddflow.surfaces.declared.knowledge import BY_TOOL
    from ddflow.surfaces.mcp import TOOLS
    from ddflow.surfaces.registry import Command

    declared = BY_TOOL["ddflow_decision_list"]
    assert isinstance(declared, Command)
    assert declared.path == ("decision", "list")
    assert declared.payload == "rows"
    assert callable(declared.call)
    assert list(inspect.signature(declared.call).parameters) == ["repo", "a", "agent"]
    assert TOOLS[declared.tool]["api"] is declared.call
    assert TOOLS[declared.tool]["payload"] == declared.payload


def test_list_decision_parses_its_own_filters_and_refuses_other_kinds_filters() -> None:
    from ddflow.surfaces.cli import build_parser

    args = build_parser().parse_args(
        ["list", "decision", "--all", "--since", "2000-01-01", "--limit", "7"]
    )
    assert args.kind == "decision"
    assert (args.all, args.since, args.limit) == (True, "2000-01-01", 7)

    filter_cases = (("offset", "1"), ("sort", "severity"), ("state", "accepted"))
    for flag, value in filter_cases:
        # Parsing the union is intentional: the kind-specific owner must reject a filter it
        # does not declare rather than silently dropping it.
        parsed = build_parser().parse_args(["list", "decision", f"--{flag}", value])
        assert parsed.kind == "decision"


def test_b7e7ba7f86b_list_decision_matches_decision_list(repo) -> None:
    _seed_decision(repo)

    code, out, err = run_cli(repo, "list", "decision")
    assert code == 0, (out, err)
    canonical_code, canonical_out, canonical_err = run_cli(repo, "decision", "list")
    assert canonical_code == 0, (canonical_out, canonical_err)
    assert out == canonical_out
    assert "D-list-kind" in out

    code, out, err = run_cli(repo, "--json", "list", "decision", "--limit", "1")
    assert code == 0, (out, err)
    canonical_code, canonical_out, canonical_err = run_cli(
        repo, "--json", "decision", "list", "--limit", "1"
    )
    assert canonical_code == 0, (canonical_out, canonical_err)
    assert json.loads(out) == json.loads(canonical_out)
    assert [row["id"] for row in json.loads(out)] == ["D-list-kind"]


def test_list_decision_rejects_filters_not_on_the_declared_command(repo) -> None:
    _seed_decision(repo)

    for flag, value in (("offset", "1"), ("sort", "severity"), ("state", "accepted")):
        code, out, err = run_cli(repo, "list", "decision", f"--{flag}", value)
        assert code == 3, (flag, out, err)
        assert f"--{flag}" in err, (flag, out, err)


@pytest.mark.parametrize(
    ("extra", "expected_code"),
    [((), 0), (("--limit", "-1"), 3)],
    ids=("enveloped_rows", "enveloped_refusal"),
)
def test_list_decision_envelope_and_refusal_keep_canonical_schema(
    repo, extra: tuple[str, ...], expected_code: int
) -> None:
    """The alias changes parsing, not the command identity a machine consumer parses."""
    _seed_decision(repo)
    code, out, err = run_cli(repo, "config", "output.json_envelope", "true", agent="agent-a")
    assert code == 0, (out, err)

    code, out, err = run_cli(repo, "--json", "list", "decision", *extra, agent="agent-a")
    assert code == expected_code, (extra, out, err)
    canonical_code, canonical_out, canonical_err = run_cli(
        repo, "--json", "decision", "list", *extra, agent="agent-a"
    )
    assert canonical_code == expected_code, (extra, canonical_out, canonical_err)
    generic_body = json.loads(out)
    assert generic_body == json.loads(canonical_out), extra
    assert generic_body["schema"] == "decision_list@1", extra
