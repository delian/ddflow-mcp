"""Record parity (rule r-record-parity): every record kind against every capability.

A gap fails here unless `ddflow.surfaces.record_parity.EXEMPT` lists it with a reason that names the
task closing it; an exemption that is no longer needed fails too, so the list only shrinks.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.api import records as R
from ddflow.surfaces import record_parity as P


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


def test_an_unlisted_gap_is_reported(rows, monkeypatch):
    monkeypatch.setattr(P, "EXEMPT", {})
    broken = {**rows, "risk": {**rows["risk"], "edit": False}}
    assert any("risk: lacks edit" in p for p in P.audit(broken))


def test_a_stale_exemption_is_reported(rows, monkeypatch):
    monkeypatch.setattr(P, "EXEMPT", {("@engine", "append"): "RP-gap-append-verb: x"})
    fixed = {n: {**r, "append": True} for n, r in rows.items() if n in R.KINDS}
    assert any("exempts append" in p or "has append" in p for p in P.audit({**rows, **fixed}))


def test_recall_and_search_cells_are_booleans(rows):
    for name, row in rows.items():
        assert row["recall"] in (True, False), name
        assert row["search"] in (True, False), name
        assert row["mcp"] in (True, False), name


def test_declined_verbs_count_as_declared(rows):
    assert isinstance(rows["proposal"]["delete"], str)


def test_declaring_a_legacy_kind_requires_deleting_its_row(monkeypatch, rows):
    monkeypatch.setitem(R.KINDS, "task", R.KINDS["risk"])
    assert any("delete its LEGACY row" in p for p in P.audit(rows))


def test_render_lists_every_kind(rows):
    text = P.render(rows)
    for name in rows:
        assert f"| {name} |" in text


def test_a_global_exemption_is_not_stale_while_one_kind_lacks_it(rows, monkeypatch):
    monkeypatch.setattr(P, "EXEMPT", {("@engine", "append"): "RP-gap-append-verb: x"})
    some = {n: {**r, "append": n == "risk"} for n, r in rows.items() if n in R.KINDS}
    assert not any(("exempts append" in p or "has append" in p) for p in P.audit({**rows, **some}))


def test_an_exemption_of_a_kind_that_is_gone_is_reported(rows, monkeypatch):
    monkeypatch.setitem(P.EXEMPT, ("nokind", "edit"), "RP-x: y")
    assert any("names a kind that is gone" in p for p in P.audit(rows))


def test_a_blanket_exemption_of_a_complete_kind_is_reported(rows, monkeypatch):
    monkeypatch.setitem(P.EXEMPT, ("rule", "*"), "RP-x: y")
    done = {**rows, "rule": dict.fromkeys(P.CAPABILITIES, True)}
    assert any("rule lacks nothing" in p for p in P.audit(done))


def test_a_declared_kind_is_read_from_its_descriptor_not_its_legacy_probes(monkeypatch):
    monkeypatch.setitem(R.KINDS, "task", R.KINDS["risk"])
    assert P.matrix()["task"] == P.declared_row("task")


def test_audit_accepts_a_partial_matrix(rows):
    assert isinstance(P.audit({"rule": rows["rule"]}), list)


def test_a_partial_matrix_proves_no_global_exemption_stale(rows, monkeypatch):
    monkeypatch.setattr(P, "EXEMPT", {("@engine", "append"): "RP-gap-append-verb: x"})
    full = dict.fromkeys(P.CAPABILITIES, True)
    for only in ({"gate": full}, {"risk": full}):
        assert not any("exempts append" in p or "has append" in p for p in P.audit(only))


def test_an_unknown_row_is_not_covered_by_the_definition_kind_exemption():
    row = dict.fromkeys(P.CAPABILITIES, False)
    assert any("made-up: lacks create" in p for p in P.audit({"made-up": row}))


def test_an_exemption_without_a_task_id_is_reported(monkeypatch):
    monkeypatch.setitem(P.EXEMPT, ("@engine", "append"), "TODO: fix")
    assert any("names a task" in p for p in P.audit({}))


def test_a_declining_kind_does_not_hold_a_global_exemption_open(rows, monkeypatch):
    monkeypatch.setattr(P, "EXEMPT", {("@engine", "append"): "RP-gap-append-verb: x"})
    done = {
        n: {**r, "append": "declined: no" if n == "rule" else True}
        for n, r in rows.items()
        if n in R.KINDS
    }
    assert any("exempts append" in p for p in P.audit({**rows, **done}))


def test_the_research_note_table_is_the_rendered_matrix():
    """Rendered in a fresh interpreter: other tests declare and forget kinds in this one."""
    root = Path(__file__).parent.parent
    note = (root / "docs/ddflow/research/record-parity.md").read_text()
    table = "\n".join(line for line in note.splitlines() if line.startswith("|"))
    code = "from ddflow.surfaces import record_parity as P; print(P.render())"
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert table == out, "regenerate the table: see the note's header"


def test_a_kind_scoped_exemption_goes_stale_when_the_kind_has_the_capability(rows):
    fixed = {**rows, "proposal": {**rows["proposal"], "history": True}}
    assert any("proposal: has history" in p for p in P.audit(fixed))
