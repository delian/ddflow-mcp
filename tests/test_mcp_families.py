"""MTD-family-schema: a family is ONE tool with an ``action`` enum; its schema is the
deduplicated union of its members', ``as_agent`` is declared once, and a call routes to the
member with errors that name the action (D-mcp-tool-families)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ddflow.surfaces.registry import properties_schema
from ddflow.surfaces.tools import TOOLS
from ddflow.surfaces.tools import families as F
from ddflow.surfaces.tools import family_schema as FS

FAMILY_NAMES = [f.name for f in F.FAMILIES.values() if not f.single]

ALWAYS = True  # a new tool needs its family placement; no import reaches this file (B733a792c10)


def test_one_listing_per_family_and_none_for_singles():
    names = [e["name"] for e in FS.family_listing()]
    assert names == FAMILY_NAMES
    assert len(names) == 15


def test_a_shared_choice_parameter_lists_every_actions_values():
    """`view` belongs to `metrics` and `lanes` with different values; the union must say
    each action's, not drop one for the longer (bug B-family-view-param-one-help)."""
    view = FS.family_entry("ddflow_view")["inputSchema"]["properties"]["view"]["description"]
    assert "metrics: summary" in view  # metrics' clause names its own first value
    for value in ("forecast", "retro", "skips", "stages", "locks", "swarm"):
        assert value in view
    assert "skips, lanes, stages" in view  # `lanes` is a metrics view too, metrics' own run
    assert "lanes: state" in view  # lanes' clause names its own first value
    for value in ("brief", "advise", "fleet", "resume"):
        assert value in view


@pytest.mark.parametrize("family", FAMILY_NAMES)
def test_schema_has_the_action_enum_and_the_union_of_the_members_arguments(family):
    entry = FS.family_entry(family)
    schema = entry["inputSchema"]
    members = F.FAMILIES[family].members
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema.get("required") == (None if family in TOOLS else ["action"])
    action = schema["properties"]["action"]
    assert action["type"] == "string"
    assert action["enum"] == list(F.FAMILIES[family].actions())
    # D-mtd-narrow-families-test-edit: an optional argument of a rarely used tool is not listed
    # ... unless it is a joined per-action parameter, which keeps its clause (`unlisted_arg`).
    joined = FS._joined_params(F.FAMILIES[family])
    union = {
        n
        for t in members.values()
        for n, (_kind, _text, req) in TOOLS[t]["properties"].items()
        if not FS.unlisted_arg(t, n, req) or n in joined
    }
    if "action" in union:
        union = (union - {"action"}) | {"op"}
    union |= {"as_agent"} if any(not TOOLS[t].get("identify") for t in members.values()) else set()
    assert set(schema["properties"]) == union | {"action"}
    for action_name in F.FAMILIES[family].actions():
        assert action_name in entry["description"]


@pytest.mark.parametrize("family", FAMILY_NAMES)
def test_as_agent_is_declared_once_exactly_when_a_member_takes_it(family):
    schema = FS.family_entry(family)["inputSchema"]
    takes = any(not TOOLS[t].get("identify") for t in F.FAMILIES[family].members.values())
    assert list(schema["properties"]).count("as_agent") == int(takes)


def test_a_property_two_members_type_differently_is_a_union_type():
    admin = FS.family_entry("ddflow_admin")["inputSchema"]["properties"]
    assert sorted(admin["apply"]["type"]) == ["boolean", "string"]
    assert sorted(admin["status"]["type"]) == ["boolean", "string"]
    assert FS.family_entry("ddflow_gate")["inputSchema"]["properties"]["id"]["type"] == "string"


def test_route_resolves_the_member_and_drops_the_action():
    r = FS.route(
        "ddflow_gate", {"action": "record", "id": "T1", "gate": "critic", "outcome": "passed"}
    )
    assert r.tool == "ddflow_gate_record"
    assert r.args == {"id": "T1", "gate": "critic", "outcome": "passed"}
    assert r.display == "ddflow_gate action=record"


def test_a_members_own_action_argument_is_op_in_its_family():
    assert not {t for t in TOOLS if "op" in TOOLS[t]["properties"]}
    owners = {t: F.placement(t) for t in TOOLS if "action" in TOOLS[t]["properties"]}
    assert (
        len(owners) == 7
    )  # `ddflow_perf` (action=perf) joined the `view` family (fix-B92ab2d8f54); so did
    # `ddflow_roadmap_review` (action=roadmap, RR-lint), whose operations (lint, check, ...) are its `action`
    for tool, (family, action) in owners.items():
        props = FS.family_entry(family)["inputSchema"]["properties"]
        assert props["action"]["enum"] and "op" in props
        assert action in props["op"]["description"]
        r = FS.route(family, {"action": action, "op": "status"})
        assert r.tool == tool
        assert r.args == {"action": "status"}


def test_op_is_unknown_for_an_action_that_has_no_action_argument_of_its_own():
    err = FS.route("ddflow_gate", {"action": "list", "op": "x"})
    assert isinstance(err, str)
    assert "ddflow_gate action=list" in err and "unknown argument(s): op" in err


def test_route_of_a_name_that_is_no_family_or_a_hot_single_is_none():
    assert FS.route("ddflow_brief", {"action": "x"}) is None
    assert FS.route("ddflow_nope", {}) is None
    assert FS.route("ddflow_gate_record", {"id": "x"}) is None


def test_an_unknown_action_names_the_actions():
    err = FS.route("ddflow_gate", {"action": "frobnicate"})
    assert isinstance(err, str)
    assert "frobnicate" in err
    for a in F.FAMILIES["ddflow_gate"].members:
        assert a in err


def test_a_missing_action_names_the_actions():
    err = FS.route("ddflow_bug", {"summary": "s"})
    assert isinstance(err, str)
    assert "action" in err
    assert all(a in err for a in F.FAMILIES["ddflow_bug"].members)


def test_self_named_family_tools_without_an_action_are_the_legacy_tool():
    assert FS.route("ddflow_doctor", {}) is None
    assert FS.route("ddflow_workflow", {}) is None
    r = FS.route("ddflow_doctor", {"action": "check"})
    assert r.tool == "ddflow_doctor"


def test_a_listed_argument_text_stays_short_and_says_when_it_was_cut():
    """A family lists the union of its members' arguments, so a long text costs every session
    that loads the family. The member keeps it whole; only the listing is cut."""
    for family in FAMILY_NAMES:
        for name, prop in FS.family_entry(family)["inputSchema"]["properties"].items():
            if name != FS.OP and name not in FS._joined_params(F.FAMILIES[family]):
                # `op` and a joined per-action parameter list one clause per member, each
                # one needed
                assert len(prop.get("description", "")) <= FS.LISTED_TEXT_MAX, (family, name)
    full = FS.member_props("ddflow_lesson_add")["pattern"][1]
    listed = FS.family_entry("ddflow_memory")["inputSchema"]["properties"]["pattern"]["description"]
    assert len(full) > FS.LISTED_TEXT_MAX and listed.endswith(FS.CUT_MARK)
    assert full.startswith(listed.removesuffix(FS.CUT_MARK))


def test_a_short_text_is_listed_whole_and_a_sentence_end_is_where_a_long_one_stops():
    assert FS._listed("Short enough.") == "Short enough."
    long_tail = "x " * FS.LISTED_TEXT_MAX
    assert FS._listed(f"First sentence. {long_tail}") == f"First sentence.{FS.CUT_MARK}"
    room = FS.LISTED_TEXT_MAX - len(FS.CUT_MARK)
    exact = "A " + "B" * (room - 3) + "."  # a sentence ending on the last character that fits
    assert FS._listed(f"{exact} {long_tail}") == exact + FS.CUT_MARK
    cut = FS._listed(long_tail)
    assert cut.endswith(FS.CUT_MARK) and len(cut) <= FS.LISTED_TEXT_MAX


def test_the_whole_families_surface_is_much_smaller_than_the_flat_one():
    flat = sum(len(json.dumps(_flat(t), separators=(",", ":")).encode()) for t in TOOLS)
    fams = sum(len(json.dumps(e, separators=(",", ":")).encode()) for e in FS.family_listing())
    singles = sum(len(json.dumps(_flat(t), separators=(",", ":")).encode()) for t in F.HOT_SINGLES)
    assert fams + singles < 0.6 * flat
    # measured 55,498 (the research estimated 53,312); the per-action `view` join grew the
    # bounded tail, not the flat surface.
    # 56_300 (raised, B470534f9fd): the `bug` family's pinned `reopen`/`tag` actions list two
    # action clauses in the description and two enum values; the list measures 56,139 with them.
    # 57_000 (raised, GM-surface-counts): the `suggest` (ddflow_lease), `lanes` (ddflow_view)
    # and `research_add`/`research show` (ddflow_task) action clauses each add a per-action
    # description clause and enum value; the list measures 56,774 with them.
    # 59_000 (raised, B92ab2d8f54): the view family grew again (ddflow_perf joined);
    # the list measures 58,178 on main.
    # 60_000 (raised, CO-phase-close): ddflow_phase_close gained --base and --dry-run args
    # (the worked door); the list measures 59,232 with them.
    assert fams + singles < 60_000


def _flat(tool):
    schema = properties_schema(FS.member_props(tool))
    return {"name": tool, "description": TOOLS[tool]["description"], "inputSchema": schema}


def test_missing_required_arguments_are_found_per_action():
    r = FS.Routed("ddflow_gate_record", {}, "ddflow_gate action=record")
    assert FS.missing_required(r) == ["id", "gate", "outcome"]
    err = FS.route("ddflow_gate", {"action": "record"})
    assert err == "ddflow_gate action=record: missing required argument(s): id, gate, outcome"
    r = FS.route("ddflow_gate", {"action": "record", "id": "T", "gate": "ci", "outcome": "passed"})
    assert FS.missing_required(r) == []


def test_an_argument_the_action_does_not_take_is_said_with_the_action_and_its_known_ones():
    err = FS.route("ddflow_gate", {"action": "list", "bogus": "x"})
    assert err.startswith("ddflow_gate action=list: unknown argument(s): bogus. Known: ")
    assert "as_agent" in err and "bogus" not in err.split("Known: ")[1]


def test_bug_found_accepts_the_evidence_the_family_schema_advertises():
    # B-bug-found-mcp-evidence-arg-rejected: `ddflow_bug action=found` refused `evidence`,
    # whose name and shape the family union schema documents (the argument comes from the
    # `bug invalid` member). Parity between the schema and the handler: a reported bug is
    # filed with the evidence that shows it, not refused as an unknown argument.
    r = FS.route("ddflow_bug", {"action": "found", "summary": "s", "evidence": "probe"})
    assert not isinstance(r, str)
    assert r.tool == "ddflow_bug_found"
    assert r.args.get("evidence") == "probe"


def test_bug_reopen_and_tag_are_offered_as_actions():
    # B470534f9fd: the family advertised `reopen` and `reason` (from `bug invalid`) and
    # `tag` (from `bug fixed`) in its union schema, but offered no `reopen` or `tag`
    # ACTION, so a family-profile agent (the default `lean` profile) had no way to reopen
    # or retag a bug through `ddflow_bug`.
    actions = F.FAMILIES["ddflow_bug"].actions()
    assert "reopen" in actions and "tag" in actions


def test_action_reopen_routes_to_bug_invalid_with_the_selector_set():
    r = FS.route("ddflow_bug", {"action": "reopen", "id": "Bx", "reason": "it was real"})
    assert not isinstance(r, str)
    assert r.tool == "ddflow_bug_invalid"
    assert r.args == {"id": "Bx", "reason": "it was real", "reopen": True}


def test_action_tag_routes_to_bug_fixed_with_the_selector_set():
    r = FS.route("ddflow_bug", {"action": "tag", "id": "Bx", "add": "x"})
    assert not isinstance(r, str)
    assert r.tool == "ddflow_bug_fixed"
    assert r.args == {"id": "Bx", "add": "x", "tag": True}


def test_a_required_own_action_argument_is_listed_as_op_in_the_description(monkeypatch):
    props = dict(TOOLS["ddflow_queue"]["properties"])
    props["action"] = ("string", "add|run", True)
    monkeypatch.setitem(TOOLS["ddflow_queue"], "properties", props)
    desc = FS.family_entry("ddflow_view")["description"]
    assert re.search(r"\bqueue\([^)]*\bop\b", desc), desc
    assert not re.search(r"\bqueue\([^)]*\baction\b", desc), desc


def test_the_description_never_asks_for_an_argument_the_schema_lacks():
    for family in FAMILY_NAMES:
        entry = FS.family_entry(family)
        props = entry["inputSchema"]["properties"]
        listed = entry["description"].split("brackets: ", 1)[1]
        named = {
            n
            for group in re.findall(r"\(([^)]*)\)", listed)
            for n in map(str.strip, group.split(","))
            if n
        }
        assert named <= set(props), (family, named - set(props))
        for tool in F.FAMILIES[family].members.values():
            assert set(FS._requires(tool)) <= named


def test_an_explicit_null_action_is_a_missing_action_even_for_a_self_named_tool():
    err = FS.route("ddflow_doctor", {"action": None})
    assert isinstance(err, str) and "action" in err and "check" in err


def test_self_named_family_tools_do_not_advertise_action_as_required():
    assert {f for f in FAMILY_NAMES if f in TOOLS} == {"ddflow_doctor", "ddflow_workflow"}
    for f in ("ddflow_doctor", "ddflow_workflow"):
        assert "required" not in FS.family_entry(f)["inputSchema"]
        assert FS.route(f, {}) is None


def test_a_non_string_action_is_invalid_not_missing():
    for bad in (0, False, 3, ["record"]):
        err = FS.route("ddflow_gate", {"action": bad})
        assert isinstance(err, str) and "must be one of" in err and "record" in err
        assert "missing" not in err


def test_the_self_named_legacy_tool_is_a_member_of_its_own_family():
    for f, act in (("ddflow_doctor", "check"), ("ddflow_workflow", "show")):
        assert F.FAMILIES[f].members[act] == f
        props = FS.family_entry(f)["inputSchema"]["properties"]
        assert set(FS.member_props(f)) <= set(props)
