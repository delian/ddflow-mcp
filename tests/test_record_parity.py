"""Record parity (rule r-record-parity): every record kind against every capability.

A gap fails here unless `ddflow.api.records.parity.EXEMPT` lists it with a reason that names the
task closing it; an exemption that is no longer needed fails too, so the list only shrinks.
"""

from __future__ import annotations

import pytest

from ddflow.api import records as R
from ddflow.api.records import parity as P


@pytest.fixture(scope="module")
def rows():
    return P.matrix()


def test_every_kind_is_in_the_matrix(rows):
    assert set(R.KINDS) <= set(rows)
    for name in ("task", "phase", "bug", "decision", "lesson", "memory", "research"):
        assert name in rows or name in R.KINDS
    for name in ("session", "gate", "template", "lens", "role", "pack", "job"):
        assert name in rows or name in R.KINDS


def test_every_row_covers_every_capability(rows):
    for name, row in rows.items():
        assert set(P.CAPABILITIES) <= set(row), name


def test_no_unexempted_gap_and_no_stale_exemption(rows):
    assert P.audit(rows) == []


def test_exemptions_name_a_task():
    for key, why in P.EXEMPT.items():
        head = why.split(":", 1)[0].strip()
        assert head and " " not in head and "-" in head, (key, why)


def test_an_unlisted_gap_is_reported(rows):
    broken = {**rows, "risk": {**rows["risk"], "edit": False}}
    assert any("risk: lacks edit" in p for p in P.audit(broken))


def test_a_stale_exemption_is_reported(rows):
    fixed = {n: {**r, "append": True} for n, r in rows.items() if n in R.KINDS}
    assert any("append" in p for p in P.audit({**rows, **fixed}))


def test_declined_verbs_count_as_declared(rows):
    assert isinstance(rows["proposal"]["delete"], str)


def test_declaring_a_legacy_kind_requires_deleting_its_row(monkeypatch, rows):
    monkeypatch.setitem(R.KINDS, "task", R.KINDS["risk"])
    assert any("delete its LEGACY row" in p for p in P.audit(rows))


def test_render_lists_every_kind(rows):
    text = P.render(rows)
    for name in rows:
        assert f"| {name} |" in text
