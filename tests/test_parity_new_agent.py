"""PAR-new-agent-flow: `harness add` scaffolds a new agent with every catalog row
unverified, and reports its P-<agent> parity phase (the generated parity tasks) in the
same step. The plan is derived, never guessed: a fresh skeleton leaves every section out,
so every catalog row that names descriptor fields is answered ``unverified``, and the
ordering is the gap filing's descriptor-first order (in-agent features before orchestrator
features)."""

from __future__ import annotations

from ddflow.api import harness_drv as D
from ddflow.services.parity import catalog as CAT


def _field_rows() -> list[CAT.Row]:
    return [
        r for r in CAT.load().rows if r.axis in ("in_agent", "orchestrator") and r.descriptor_fields
    ]


def test_new_agent_gaps_are_the_field_bearing_rows_in_axis_order():
    gaps = D.new_agent_gaps()
    # every gap names a descriptor field; a knob row (no descriptor field) is answered
    # `none` for the skeleton, so it is never a gap.
    assert gaps and all(r.descriptor_fields for r in gaps)
    axes = [r.axis for r in gaps]
    first_orch = next(i for i, a in enumerate(axes) if a == "orchestrator")
    assert all(a == "in_agent" for a in axes[:first_orch])
    assert all(a == "orchestrator" for a in axes[first_orch:])


def test_a_fresh_skeleton_has_one_gap_per_field_bearing_row_deduped():
    rows = _field_rows()
    got = {r.feature for r in D.new_agent_gaps()}
    assert got == {r.feature for r in rows}
    assert len(got) == len(D.new_agent_gaps()), "each feature appears once (deduped)"


def test_harness_add_reports_the_parity_phase(tmp_path):
    out = D.harness_add(tmp_path, "acmenew", family="acme-cli", title="Acme New")
    assert out.ok
    assert out.data["phase"] == "P-acmenew"
    assert out.data["parity"] and len(out.data["parity"]) == len(_field_rows())
    assert "P-acmenew parity" in out.data["message"]


def test_harness_add_still_scaffolds_the_descriptor_first(tmp_path):
    out = D.harness_add(tmp_path, "acmez", family="acme-cli")
    assert out.ok
    text = (tmp_path / ".ddflow/local/harnesses/acmez.toml").read_text()
    assert 'id = "acmez"' in text
