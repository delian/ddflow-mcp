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

from ddflow.services import harness_family as F
from ddflow.services import harnessreg as HR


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
        assert F.differences(members), f"{transport}: members that differ in nothing are one harness"


def test_a_new_difference_that_the_file_does_not_list_is_named(monkeypatch):
    transport, members = next(iter(F.families().items()))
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
