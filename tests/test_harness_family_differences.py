"""OC-kilo-diff-check: nobody discovers a Kilo/opencode difference in the middle of a trial.

Every place where two members of one lane-extension family differ is a row of
``ddflow/templates/harness_family_differences.toml`` with a verdict. The descriptor rows are
DERIVED here from the shipped descriptors and compared with the file: a new difference that is
not listed fails, and so does a listed one that is gone. Each row that is not a descriptor value
has its own test below, asserting what ddflow does today (for a gap: the honest absence).

The family comes from the lane-extension registry: no harness is named in the comparison.
"""

from __future__ import annotations

import dataclasses
import json

import pytest
from test_lane_opencode import _env, approved, cat, fake_bin, tree  # noqa: F401 - fixtures

from ddflow.services import harness_family as F
from ddflow.services import harnessreg as HR
from ddflow.services.lanes.opencode import prepare as OC_prepare
from ddflow.services.lanes.opencode import select as OC_select


def _rows(kind: str) -> dict[str, dict]:
    return {r["field"]: r for r in F.rows() if r["kind"] == kind}


# ---- the derived comparison ---------------------------------------------------------------------


def test_the_registry_has_a_family_with_more_than_one_member():
    fams = F.families()
    assert fams, "no lane extension launches two harnesses: there is nothing to compare"
    for members in fams.values():
        assert len(members) > 1 and all(HR.get(m) is not None for m in members)


def test_every_descriptor_difference_is_listed_and_every_listed_one_exists():
    assert F.problems() == []


def test_every_family_has_differences_to_list():
    for transport, members in F.families().items():
        assert F.differences(members), (
            f"{transport}: members that differ in nothing are one harness"
        )


def test_a_new_difference_that_the_file_does_not_list_is_named(monkeypatch):
    members = next(iter(F.families().values()))
    first = HR.get(members[0])
    moved = dataclasses.replace(
        first, headless=dataclasses.replace(first.headless, model_flag="--some-new-model-flag")
    )
    real = HR.get
    monkeypatch.setattr(F.harnessreg, "get", lambda m: moved if m == members[0] else real(m))
    found = [p for p in F.problems() if "headless.model_flag" in p]
    assert found and "unlisted difference" in found[0] and "--some-new-model-flag" in found[0]


def test_a_listed_difference_that_disappeared_is_named(monkeypatch):
    transport, members = next(iter(F.families().items()))
    same = HR.get(members[0])
    monkeypatch.setattr(F.harnessreg, "get", lambda m: same)  # every member reads as the first
    gone = [p for p in F.problems() if "is gone" in p]
    assert len(gone) == len([r for r in _rows(F.DESCRIPTOR).values() if r["family"] == transport])


def test_a_field_listed_twice_is_named_even_when_the_last_row_is_right(monkeypatch):
    listed = F.rows()
    for kind in (F.DESCRIPTOR, F.BEHAVIOUR):
        good = next(r for r in listed if r["kind"] == kind)
        stale = dict(good, values=dict.fromkeys(good["values"], "an older value"))
        monkeypatch.setattr(
            F, "rows", lambda stale=stale: [stale, *listed]
        )  # the right row is last
        assert f"{good['family']}: {good['field']} has more than one {kind} row" in F.problems()


def test_the_same_name_as_a_descriptor_row_and_a_behaviour_row_is_two_rows(monkeypatch):
    listed = F.rows()
    first = next(r for r in listed if r["kind"] == F.DESCRIPTOR)
    monkeypatch.setattr(F, "rows", lambda: [*listed, dict(first, kind=F.BEHAVIOUR)])
    assert not [p for p in F.problems() if "more than one" in p]


def test_a_member_without_a_readable_descriptor_is_said_and_no_row_is_called_gone(monkeypatch):
    transport, members = next(iter(F.families().items()))
    real = HR.get
    monkeypatch.setattr(F.harnessreg, "get", lambda m: None if m == members[0] else real(m))
    assert F.problems() == [f"{transport}: no descriptor can be read for {members[0]}"]


def test_values_that_differ_only_by_the_members_own_name_are_one_convention():
    assert F._agree({"kilo": ".kilo/skills", "opencode": ".opencode/skills"})
    assert F._agree({"kilo": '["KILO_DB"]', "opencode": '["OPENCODE_DB"]'})
    assert not F._agree({"kilo": ".kilo/plugin/", "opencode": ".opencode/plugins/"})
    assert F._agree({"kilo": "opencode", "opencode": "opencode"})  # a shared literal stays equal


def test_a_section_only_one_member_gives_is_one_row_not_one_per_key():
    for members in F.families().values():
        found = F.differences(members)
        for field, values in found.items():
            if F.ABSENT in values.values():
                assert "." not in field
                assert not [f for f in found if f.startswith(field + ".")]


def test_every_row_has_what_its_verdict_needs():
    for r in F.rows():
        assert r["verdict"] in F.VERDICTS and r["why"], r["field"]
        if r["verdict"] == "gap":
            assert r["owner"], r["field"]
        if r["verdict"] == "unverified":
            assert r["probe"], r["field"]


# ---- the rows that are not descriptor values: one test each, of what ddflow does today -----------

FAMILY = "opencode-process"


def _behaviour(field: str) -> dict:
    row = _rows(F.BEHAVIOUR)[field]
    assert row["family"] == FAMILY and set(row["values"]) == set(F.families()[FAMILY])
    return row


def test_every_behaviour_row_has_a_test_of_its_own_here():
    tests = {
        n.removeprefix("test_behaviour_") for n in globals() if n.startswith("test_behaviour_")
    }
    assert tests == set(_rows(F.BEHAVIOUR))


def test_behaviour_qa_store():
    """A person's answer in the harness's own question tool is read from Kilo's store only."""
    import inspect

    from ddflow.services.approvals import harness as AH

    row = _behaviour("qa_store")
    assert row["verdict"] == "gap" and row["values"]["opencode"] == "no reader"
    assert "kilo" in AH.KILO_DB.parts and callable(AH.scan_kilo)
    assert (
        "opencode" not in inspect.getsource(AH).lower()
    )  # the honest absence, until the owner lands


def test_behaviour_meter_store():
    """The local token meter has a store row for Kilo and none for opencode."""
    from ddflow.services import meters_base as MB

    row = _behaviour("meter_store")
    assert row["verdict"] == "gap"
    metered = {sec["harness"] for sec in MB.sources().values() if isinstance(sec, dict)}
    assert "kilo" in metered and "opencode" not in metered


def test_behaviour_mcp_client_row():
    """Kilo's MCP client row was probed and is ranged; opencode's was read in source only."""
    from ddflow.mcpshim import clients as MC

    row = _behaviour("mcp_client_row")
    kilo, oc = MC.by_harness("kilo"), MC.by_harness("opencode")
    assert kilo.list_changed == oc.list_changed == MC.HONOURS
    assert (kilo.source, bool(kilo.verified_version), bool(kilo.min_version)) == (
        "verified",
        True,
        True,
    )
    assert (oc.source, oc.verified_version, oc.min_version) == ("source", "", None)
    assert row["verdict"] == "unverified"


def test_behaviour_stream_rules():
    """One set of stream rules serves the family, and its recorded evidence is Kilo's stream."""
    from ddflow.services.lanes import opencode as OC

    row = _behaviour("stream_rules")
    read_on = next(v for k, v in OC.FACTS.items() if k.startswith("json stream shape"))[0]
    assert "kilo" in read_on and "opencode" not in read_on
    assert row["verdict"] == "unverified" and row["owner"]


def test_behaviour_plugin_events():
    """Both members take the lane guard as a plugin in the lane home; the event names are unread."""
    from ddflow.services.lanes import opencode as OC
    from ddflow.services.swarm import lanehooks as LH

    row = _behaviour("plugin_events")
    assert LH.DOORS["kilo"] == LH.DOORS["opencode"] == ("plugin-home", "verified")
    status = next(v for k, v in OC.FACTS.items() if k.startswith("plugin dirs"))[1]
    assert "event names unverified" in status and row["verdict"] == "unverified"


@pytest.mark.parametrize(("name", "ver"), [("kilo", "7.8.40"), ("opencode", "2.4.1")])
def test_behaviour_self_update(tmp_path, tree, name, ver):  # noqa: F811 - the fixture
    """Detect only (Q1dca95bf9f): a lane's private config carries no autoupdate key, for either."""
    repo, wt, home = tree
    d, _ = fake_bin(tmp_path, name=name, ver=ver)
    b = OC_select(which=lambda n, path=None: str(d / n) if (d / n).exists() else None)
    lp = OC_prepare(cat(tmp_path), "lan-vllm", repo=repo, worktree=wt, home=home, agent="lane-7",
                    prompt="p", item="X-1", state=approved(name), binary=b)  # fmt: skip
    assert b.name == name and b.version == ver
    doc = json.loads(lp.endpoint.config.read_text(encoding="utf-8"))
    assert "autoupdate" not in json.dumps(doc)
    assert _behaviour("self_update")["owner"] == "OC-fact-version-drift-note"
