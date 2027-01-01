"""`ddflow brief --for-agent NAME ITEM`: the standard launch brief of a subagent (DX-agent-brief).

The standard text lives in one template; the item adds its own part; config can switch sections
off, cap the length and add project text; a project template replaces the shipped one."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers_answered_ask import answered_ask

from ddflow.config_sections.session import AGENT_BRIEF_SECTIONS
from ddflow.services import agent_brief as AB
from ddflow.surfaces.mcp import Server


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    run_cli(
        repo,
        "task",
        "add",
        "T1",
        "--title",
        "Widen the widget",
        "--body",
        "Make the widget wider without touching the gadget.",
        "--globs",
        "src/widget.py,tests/test_widget.py",
    )
    return repo


def brief(repo, *extra, name="sub-1", item="T1"):
    return run_cli(repo, "brief", "--for-agent", name, item, *extra)


def test_the_brief_carries_the_item_the_agent_flag_the_pin_recipe_and_the_lease_rule(proj):
    code, out, err = brief(proj)
    assert code == 0, err
    assert "`T1`" in out and "Widen the widget" in out
    assert "--agent sub-1" in out
    assert "ddflow pins regenerate" in out
    assert "ddflow heartbeat T1" in out and "ddflow claim T1" in out
    assert "src/widget.py, tests/test_widget.py" in out
    assert "git merge main" in out
    for rule in ("git stash", "pkill", "ddflow tests --item T1", "ddflow review show T1"):
        assert rule in out, rule


def test_a_note_and_the_project_addition_ride_along(proj):
    run_cli(proj, "config", "session.agent_brief_extra", "Run the suite with make check.")
    out = brief(proj, "--note", "start with the parser")[1]
    assert "start with the parser" in out
    assert "## This project" in out and "make check" in out


def test_a_governing_decision_is_quoted(proj):
    run_cli(
        proj,
        "decision",
        "add",
        "--id",
        "D-wide",
        "--title",
        "Widgets are wide",
        "--decision",
        "Every widget is at least 80 columns.",
        "--globs",
        "src/widget.py",
    )
    out = brief(proj)[1]
    assert 'id="D-wide"' in out and "Every widget is at least 80 columns." in out


def test_json_has_the_sections_and_the_brief(proj):
    code, out, _ = run_cli(proj, "--json", "brief", "--for-agent", "sub-1", "T1")
    data = json.loads(out)
    assert code == 0 and data["for_agent"] == "sub-1" and data["item"] == "T1"
    assert set(data["sections"]) <= set(AGENT_BRIEF_SECTIONS)
    assert {"identity", "item", "start", "tests", "reviews", "forbidden", "report"} <= set(
        data["sections"]
    )
    assert data["sections"]["identity"] in data["brief"]


def test_a_section_can_be_switched_off_by_config(proj):
    assert run_cli(proj, "config", "session.agent_brief_off", "filing,forbidden")[0] == 0
    sections = json.loads(run_cli(proj, "--json", "brief", "--for-agent", "a", "T1")[1])["sections"]
    assert "filing" not in sections and "forbidden" not in sections and "start" in sections


def test_an_unknown_section_name_is_refused_by_config(proj):
    assert run_cli(proj, "config", "session.agent_brief_off", "nonsense")[0] != 0


def test_the_ceiling_cuts_neither_the_rules_nor_the_name_of_a_decision(proj):
    run_cli(
        proj,
        "decision",
        "add",
        "--id",
        "D-wide",
        "--title",
        "Widgets are wide",
        "--decision",
        "Every widget is at least 80 columns.",
        "--globs",
        "src/widget.py",
    )
    whole = json.loads(run_cli(proj, "--json", "brief", "--for-agent", "a", "T1")[1])
    assert "decisions" in whole["sections"] and whole["over"] is False
    run_cli(proj, "config", "session.agent_brief_max_chars", str(len(whole["brief"]) - 20))
    cut = json.loads(run_cli(proj, "--json", "brief", "--for-agent", "a", "T1")[1])
    assert "pins regenerate" in cut["brief"] and "80 columns" in cut["brief"]
    run_cli(proj, "config", "session.agent_brief_max_chars", "10")
    tiny = json.loads(run_cli(proj, "--json", "brief", "--for-agent", "a", "T1")[1])
    assert "pins regenerate" in tiny["brief"] and tiny["over"] is True
    assert "lessons" not in tiny["sections"]
    # no room for its text: the decision that binds the item is named all the same
    assert "decision applicable T1" in tiny["sections"]["decisions"]
    assert "D-wide" in tiny["sections"]["decisions"] and "80 columns" not in tiny["brief"]


def test_the_ceiling_leaves_a_short_brief_whole(proj):
    run_cli(proj, "config", "session.agent_brief_max_chars", "0")
    assert "pins regenerate" in brief(proj)[1]


def test_a_budgeted_brief_points_to_lessons_that_did_not_fit(proj):
    code, _, err = run_cli(
        proj,
        "lesson",
        "add",
        "--id",
        "L-widget",
        "--title",
        "Widen the widget",
        "--rule",
        "Measure the widget before widening. " * 12,
    )
    assert code == 0, err
    prompts = proj / ".ddflow" / "prompts"
    prompts.mkdir(parents=True, exist_ok=True)
    (prompts / "agent_brief.md").write_text(
        "<!-- section: identity -->\nReview the widget measurements.\n"
        "<!-- section: rules -->\nBinding rules carry through.\n"
        "<!-- section: lessons -->\n{{ lessons_text }}\n",
        encoding="utf-8",
    )
    assert run_cli(proj, "config", "session.agent_brief_lean_chars", "0")[0] == 0

    def brief_at(cap):
        assert run_cli(proj, "config", "session.agent_brief_max_chars", str(cap))[0] == 0
        code, out, err = run_cli(proj, "--json", "brief", "--for-agent", "a", "T1")
        assert code == 0, err
        return json.loads(out)

    whole = brief_at(0)
    assert 'id="L-widget"' in whole["sections"]["lessons"]
    mandatory = "\n\n".join(whole["sections"][section] for section in ("identity", "rules")) + "\n"
    mandatory_bytes = len(mandatory.encode("utf-8"))
    cap = mandatory_bytes + 140
    cut = brief_at(cap)
    lesson_section = cut["sections"].get("lessons", "")
    assert "1 omitted. Run `ddflow lesson show L-widget`" in lesson_section
    command = lesson_section.split("`")[1].split()
    assert command == ["ddflow", "lesson", "show", "L-widget"]
    code, out, err = run_cli(proj, *command[1:])
    assert code == 0, err
    assert "Measure the widget before widening." in out
    assert cut["sections"]["rules"] == whole["sections"]["rules"]
    assert len(cut["brief"].encode("utf-8")) <= cap and cut["over"] is False
    assert whole["lessons_shown"] == 1 and cut["lessons_shown"] == 0

    tiny = brief_at(mandatory_bytes)
    assert tiny["brief"] == mandatory and tiny["lessons_shown"] == 0
    assert run_cli(proj, "config", "session.agent_brief_off", "lessons")[0] == 0
    off = brief_at(0)
    assert off["brief"] == mandatory and off["lessons_shown"] == 0


def test_a_project_template_replaces_the_shipped_text(proj):
    d = proj / ".ddflow" / "prompts"
    d.mkdir(parents=True, exist_ok=True)
    (d / "agent_brief.md").write_text(
        "<!-- section: identity -->\nCompany agent {{ agent }} on {{ item }}.\n"
        "<!-- section: start -->\nGo.\n"
    )
    out = brief(proj)[1]
    assert out.startswith("Company agent sub-1 on T1.") and "pins regenerate" not in out


def test_an_unknown_item_and_a_bad_agent_name_fail(proj):
    assert brief(proj, item="NOPE")[0] == 1
    assert brief(proj, name="a b")[0] == 1
    assert brief(proj, name="x; rm -rf /")[0] == 1


def test_brief_without_for_agent_is_still_the_session_pack(proj):
    out = run_cli(proj, "brief")[1]
    assert "## Start" not in out and "ddflow subagent" not in out


def test_mcp_serves_the_launch_brief(proj):
    reply = Server(proj).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_brief", "arguments": {"item": "T1", "for_agent": "m1"}},
        }
    )
    body = json.dumps(reply["result"])
    assert "--agent m1" in body and "pins regenerate" in body


def test_the_template_splits_into_the_declared_sections():
    text = (Path(AB.__file__).parents[1] / "templates" / "prompts" / "agent_brief.md").read_text()
    assert tuple(n for n, _ in AB.split(text)) == AGENT_BRIEF_SECTIONS


def test_the_item_may_be_given_positionally_to_the_plain_brief_too(proj):
    out = run_cli(proj, "brief", "T1")[1]
    assert "Widen the widget" in out


def test_flags_of_the_other_form_are_refused_not_ignored(proj):
    assert run_cli(proj, "brief", "--note", "x")[0] == 1
    assert run_cli(proj, "brief", "--for-agent", "a")[0] == 1
    assert run_cli(proj, "brief", "--for-agent", "a", "T1", "--phase", "P1")[0] == 1


def _decide(repo, did, globs, by="operator", ask=""):
    run_cli(
        repo,
        "decision",
        "add",
        "--id",
        did,
        "--title",
        f"title {did}",
        "--decision",
        f"text {did}",
        "--by",
        by,
        *(["--globs", globs] if globs else []),
        *(["--ask", ask] if ask else []),
    )


def _decision_ids(out):
    import re

    return re.findall(r'kind="decision" id="([^"]+)"', out)


def test_decisions_rank_glob_matches_before_unscoped_and_operator_before_agent(proj, monkeypatch):
    _decide(proj, "D-unscoped", "", ask=answered_ask(proj, monkeypatch))
    _decide(proj, "D-broad", "**", ask=answered_ask(proj, monkeypatch))
    _decide(proj, "D-a-agent", "src/widget.py", by="agent")
    _decide(proj, "D-z-operator", "src/widget.py", ask=answered_ask(proj, monkeypatch))
    ids = _decision_ids(brief(proj)[1])
    order = ["D-z-operator", "D-a-agent", "D-broad", "D-unscoped"]
    assert [i for i in ids if i in order] == order


def test_pinned_decisions_come_first_whatever_the_cap(proj):
    _decide(proj, "D-op-match", "src/widget.py")
    _decide(proj, "D-standing", "docs/x.md")
    run_cli(proj, "config", "session.agent_brief_pin_decisions", "D-standing")
    run_cli(proj, "config", "session.agent_brief_decisions", "1")
    ids = _decision_ids(brief(proj)[1])
    assert ids[0] == "D-standing" and "D-op-match" not in ids
    assert "D-op-match: title D-op-match" in brief(proj)[1]


def test_unknown_pinned_ids_do_not_widen_the_cap(proj):
    for n in ("D-a", "D-b", "D-c"):
        _decide(proj, n, "src/widget.py")
    run_cli(proj, "config", "session.agent_brief_pin_decisions", "D-x,D-y,D-z,D-w")
    run_cli(proj, "config", "session.agent_brief_decisions", "2")
    assert len(_decision_ids(brief(proj)[1])) == 2


def _applied(did, reason, globs):
    from types import SimpleNamespace as NS

    rec = NS(id=did, kind="decision", scope=NS(globs=globs), enforcement="warn", priority=0)
    return NS(record=rec, reason=reason)


def test_a_broad_glob_match_ranks_before_a_decision_that_does_not_match_the_files():
    from ddflow.services.guidance.resolve import GLOBS

    applied = [
        _applied("D-aaa-other", "tag", ["docs/**"]),
        _applied("D-zzz-broad", GLOBS, ["**"]),
        _applied("D-mmm-narrow", GLOBS, ["src/x.py"]),
    ]
    assert AB.decision_order(applied) == ["D-mmm-narrow", "D-zzz-broad", "D-aaa-other"]


def test_the_brief_gives_each_agent_a_private_scratch_directory(proj):
    """B-scratchpad-shared-between-agents: a lead's scratchpad is shared by all its subagents;
    two wrote `cr1.out` and one overwrote the other's critic output."""
    texts = {}
    for name in ("sub-7", "sub-8"):
        code, out, err = brief(proj, name=name)
        assert code == 0, err
        line = next(ln for ln in out.splitlines() if "scratchpad" in ln)
        assert "write only there" in line and "never a bare name" in line
        assert "shared by every subagent" in line and f"named exactly `{name}`" in line, line
        assert "<scratchpad>" not in out  # no unfilled placeholder
        texts[name] = line
    assert texts["sub-7"] != texts["sub-8"]


def test_brief_and_lane_instructions_state_headless_autonomy():
    from pathlib import Path

    from ddflow.services import agent_brief  # noqa: F401
    from ddflow.services.lanes import opencode as OC

    brief = (Path(__file__).parent.parent / "ddflow/templates/prompts/agent_brief.md").read_text()
    instr = OC.instructions("a", "i", Path("/w"))
    for text in (brief, instr):
        low = text.lower()
        assert "nobody can answer" in low and "pre-authorised" in low
        assert "never end your turn to ask" in low
