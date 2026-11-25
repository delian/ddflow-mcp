"""`ddflow history` as a viewer: agent shard filters, --tail, compact lines, bounded JSON."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.surfaces.history_verbs import HISTORY_VERBS


def _shard(repo: Path, agent: str, rows: list[dict]) -> None:
    d = repo / ".ddflow" / "events"
    d.mkdir(parents=True, exist_ok=True)
    out = []
    for i, r in enumerate(rows):
        out.append(
            {
                "id": f"e{agent}{i}",
                "ts": f"2026-09-26T10:0{i}:00",
                "lamport": r.get("lamport", 1000 + i),
                "agent": agent,
                "kind": r.get("kind", "item.blocked"),
                "subject": r.get("subject", "T9"),
                "data": r.get("data", {"reason": f"{agent} reason {i}"}),
            }
        )
    (d / f"{agent}.jsonl").write_text("\n".join(json.dumps(x) for x in out) + "\n")


def _two_agents(repo: Path) -> None:
    run_cli(repo, "init")
    _shard(repo, "alpha", [{} for _ in range(3)])
    _shard(repo, "beta", [{"lamport": 2000 + i} for i in range(3)])


def test_agent_narrows_to_one_shard(repo):
    _two_agents(repo)
    code, out, err = run_cli(repo, "--json", "history", "--agent", "alpha", "--limit", "100")
    assert code == 0, err
    evs = json.loads(out)["events"]
    assert evs and {e["agent"] for e in evs} == {"alpha"}


def test_by_agent_flag_matches_the_kept_agent_alias_without_a_new_warning(repo):
    """B29c82c5a8d: CLI by-agent and the kept agent spelling filter identically."""
    _two_agents(repo)
    kept_code, kept_out, _ = run_cli(
        repo, "--json", "history", "--agent", "alpha", "--limit", "100"
    )
    code, out, err = run_cli(repo, "--json", "history", "--by-agent", "alpha", "--limit", "100")
    assert (kept_code, code) == (0, 0), err
    assert err == ""
    assert json.loads(out)["events"] == json.loads(kept_out)["events"]


def test_global_identity_agent_is_not_the_history_alias(repo):
    """Global --agent stays canonical; only post-history --agent is the shard alias."""
    _two_agents(repo)
    code, out, err = run_cli(
        repo,
        "--agent",
        "cli-identity",
        "--json",
        "history",
        "--by-agent",
        "alpha",
        "--limit",
        "100",
    )
    assert code == 0, err
    assert err == ""
    assert {event["agent"] for event in json.loads(out)["events"]} == {"alpha"}

    alias_code, _, alias_err = run_cli(repo, "history", "--agent", "alpha", "--tail", "1")
    assert alias_code == 0
    assert "deprecated" in alias_err and "use '--by-agent'" in alias_err


def test_used_aliases_keeps_namespace_only_and_flags_only_callers():
    from ddflow.surfaces.cli import build_parser
    from ddflow.surfaces.registry import used_aliases

    parser = build_parser()
    parsed = parser.parse_args(["history", "--agent", "alpha"])

    assert used_aliases(parser, parsed) == []
    only_flags = used_aliases(parser, parsed, ["--agent", "alpha"])
    assert [alias.old for alias in only_flags] == ["--agent"]
    collision = parser.parse_args(["history", "--agent", "history"])
    collision_flags = used_aliases(parser, collision, ["--agent", "history"])
    assert [alias.old for alias in collision_flags] == ["--agent"]


def test_used_aliases_keeps_group_flags_before_leaf_commands():
    import argparse

    from ddflow.surfaces.registry import Alias, used_aliases

    root = argparse.ArgumentParser()
    groups = root.add_subparsers(dest="group", required=True)
    group = groups.add_parser("view")
    group.add_argument("--new")
    action = group._actions[-1]
    group._option_string_actions["--old"] = action
    group._compat_flags = {"--old": Alias("flag", "--old", "--new", "0.2.13")}
    leaves = group.add_subparsers(dest="leaf", required=True)
    leaves.add_parser("log")
    typed = ["view", "--old", "x", "log"]

    aliases = used_aliases(root, root.parse_args(typed), typed)
    assert [alias.old for alias in aliases] == ["--old"]


def test_option_value_positions_include_explicit_integer_arities():
    import argparse

    from ddflow.surfaces.registry._aliases import _option_value_positions

    parser = argparse.ArgumentParser()
    parser.add_argument("--one", nargs=1)
    parser.add_argument("--two", nargs=2)
    parser.add_argument("--flag", action="store_true")
    parser.add_argument("--optional", nargs="?")

    tokens = ["--one", "history", "--two", "view", "log", "--flag"]
    assert _option_value_positions(parser, tokens) == {1, 3, 4}
    trailing_optional = ["history", "--optional"]
    assert _option_value_positions(parser, trailing_optional) == set()

    variable = argparse.ArgumentParser()
    variable.add_argument("--files", nargs="+")
    variable.add_argument("--by-agent")
    abbreviated = ["--files", "a", "--by", "x", "history"]
    assert _option_value_positions(variable, abbreviated) == {1, 3}
    attached = ["--files", "a", "--by=x", "history"]
    assert _option_value_positions(variable, attached) == {1}
    attached_variable = ["--files=a", "history"]
    assert _option_value_positions(variable, attached_variable) == set()
    variable.add_argument("--optional", nargs="?")
    attached_optional = ["--optional=x", "history"]
    assert _option_value_positions(variable, attached_optional) == set()
    doubled_dash = ["--one", "x", "--", "history"]
    assert _option_value_positions(parser, doubled_dash) == {1}


def test_variable_option_values_do_not_capture_a_command_word():
    import argparse

    from ddflow.surfaces.registry import Alias, used_aliases

    root = argparse.ArgumentParser()
    root.add_argument("--files", nargs="+")
    root.add_argument("--agent")
    commands = root.add_subparsers(dest="command", required=True)
    history = commands.add_parser("history")
    history.add_argument("--by-agent")
    action = history._actions[-1]
    history._option_string_actions["--agent"] = action
    history._compat_flags = {"--agent": Alias("flag", "--agent", "--by-agent", "0.2.13")}
    typed = ["--files", "history", "--agent", "reviewer", "history"]

    assert used_aliases(root, root.parse_args(typed), typed) == []
    actual_alias = [*typed, "--agent", "alpha"]
    aliases = used_aliases(root, root.parse_args(actual_alias), actual_alias)
    assert [alias.old for alias in aliases] == ["--agent"]


def test_tail_is_last_n_oldest_first(repo):
    _two_agents(repo)
    code, out, err = run_cli(repo, "--json", "history", "--agent", "alpha", "--tail", "2")
    assert code == 0, err
    evs = json.loads(out)["events"]
    assert [e["data"]["reason"] for e in evs] == ["alpha reason 1", "alpha reason 2"]


def test_compact_line_has_time_agent_kind_subject_summary(repo):
    _two_agents(repo)
    code, out, _ = run_cli(repo, "history", "--agent", "beta", "--tail", "1")
    assert code == 0
    line = next(ln for ln in out.splitlines() if "beta" in ln)
    assert line.split()[:2] == ["2026-09-26", "10:02"]
    assert "beta" in line and "T9" in line and HISTORY_VERBS["item.blocked"] in line
    assert "beta reason 2" in line


def test_json_truncates_large_payloads_with_a_note(repo):
    run_cli(repo, "init")
    _shard(repo, "alpha", [{"data": {"text": "x" * 5000}}])
    code, out, _ = run_cli(repo, "--json", "history", "--agent", "alpha")
    assert code == 0
    ev = json.loads(out)["events"][0]
    assert len(ev["data"]["text"]) < 1000
    assert "truncated" in ev["data"]["text"]
    assert ev.get("truncated") is True


def test_unknown_agent_is_nothing_not_everything(repo):
    _two_agents(repo)
    code, _out, _ = run_cli(repo, "history", "--agent", "nobody")
    assert code == 2


def test_tail_with_bad_value_is_refused(repo):
    _two_agents(repo)
    code, _out, _ = run_cli(repo, "history", "--tail", "0")
    assert code != 0


def test_mcp_history_reaches_agent_and_tail(repo):
    from ddflow import api

    _two_agents(repo)
    out = api.history(repo, by_agent="beta", tail=2)
    assert [e["data"]["reason"] for e in out.data["events"]] == ["beta reason 1", "beta reason 2"]


def test_json_truncates_nested_payloads_too(repo):
    run_cli(repo, "init")
    _shard(repo, "alpha", [{"data": {"p": {"log": "y" * 5000}, "c": ["z" * 5000]}}])
    code, out, _ = run_cli(repo, "--json", "history", "--agent", "alpha")
    assert code == 0
    ev = json.loads(out)["events"][0]
    assert len(ev["data"]["p"]["log"]) < 1000 and len(ev["data"]["c"][0]) < 1000
    assert ev["truncated"] is True
