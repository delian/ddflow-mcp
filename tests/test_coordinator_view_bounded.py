"""B-coordinator-view-unbounded: every waiting lane repeated the whole list of blocked items."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lanes_fixture import T0, Log, build_inputs

from ddflow.api import lane_views as LV
from ddflow.services import lanes as LN
from ddflow.services.lanes import states as S

HOLDERS, WAITING, ITEMS = 4, 12, 400


def _ledger():
    g = Log()
    for h in range(HOLDERS):
        g.task(f"H{h}", f"f{h}.py")
        g.session(f"holder-{h}", f"h{h}", T0)
        g.claim(f"holder-{h}", f"H{h}", T0, f"f{h}.py")
    for i in range(ITEMS):  # the first holder blocks most: the others must be seen all the same
        g.task(f"W{i:03}", f"f{max(0, i - ITEMS + HOLDERS)}.py")
    for w in range(WAITING):
        g.session(f"idle-{w}", f"i{w}", T0)
    st, cfg, plan = build_inputs(g.events, T0 + 60)
    return LN.build(g.events, st, cfg, T0 + 60, plan), cfg


@pytest.mark.parametrize("view", ["coordinator", "state"])
def test_the_view_of_a_big_queue_fits_in_one_answer(tmp_path, monkeypatch, view):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "config.toml").write_text("")
    ledger, cfg = _ledger()
    monkeypatch.setattr(LV.LN, "build", lambda *_a, **_kw: ledger)
    out = LV.lanes(tmp_path, view=view, now=T0 + 60)
    assert sum(ln["state"] == S.WAIT_GLOB for ln in out.data["lanes"]) == WAITING
    assert len(json.dumps(out.data, indent=2)) < cfg.output.max_chars


@pytest.mark.parametrize("view", ["state", "lead", "coordinator"])
@pytest.mark.parametrize("show_all", [True, False])
def test_all_means_all_in_every_view_that_lists_lanes(tmp_path, monkeypatch, view, show_all):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "config.toml").write_text("")
    ledger, _cfg = _ledger()
    monkeypatch.setattr(LV.LN, "build", lambda *_a, **_kw: ledger)
    lanes = LV.lanes(tmp_path, view=view, now=T0 + 60, show_all=show_all).data["lanes"]
    assert max(len(ln["stalls"]) for ln in lanes) == (ITEMS if show_all else HOLDERS)


def test_the_lanes_of_a_big_queue_fit_in_one_answer():
    ledger, cfg = _ledger()
    waiting = [ln for ln in ledger if ln.state == S.WAIT_GLOB]
    assert len(waiting) == WAITING and all(len(ln.stalls) == ITEMS for ln in waiting)
    rows = LV.lane_rows(ledger, cfg, T0 + 60)
    assert len(json.dumps(rows, indent=2)) < cfg.output.max_chars


def test_a_cut_list_says_how_many_there_are_and_shows_every_holder_first():
    ledger, cfg = _ledger()
    for row in LV.lane_rows(ledger, cfg, T0 + 60):
        if row["state"] != S.WAIT_GLOB:
            assert row["stalls"] == [] and row["stalls_total"] == 0
            continue
        assert row["stalls_total"] == ITEMS
        assert {s["holder"] for s in row["stalls"]} == {f"holder-{h}" for h in range(HOLDERS)}
        assert set(row["stalls"][0]) == {"item", "holder", "held_item", "detail"}


@pytest.mark.parametrize(("cap", "shown"), [(0, ITEMS), (24, 2), (5, 1), (10**6, ITEMS)])
def test_the_rows_are_shared_among_the_waiting_lanes(cap, shown):
    """`[output].max_rows` in all, at least one each; 0 is no cap."""
    from dataclasses import replace

    ledger, cfg = _ledger()
    cfg = replace(cfg, output=replace(cfg.output, max_rows=cap))
    rows = [r for r in LV.lane_rows(ledger, cfg, T0 + 60) if r["state"] == S.WAIT_GLOB]
    assert {len(r["stalls"]) for r in rows} == {shown}


@pytest.mark.parametrize("allowed", [True, False])
def test_all_lifts_the_cap_where_the_project_allows_it(allowed):
    from dataclasses import replace

    ledger, cfg = _ledger()
    cfg = replace(cfg, output=replace(cfg.output, allow_full=allowed))
    rows = LV.lane_rows(ledger, cfg, T0 + 60, True)
    assert max(len(r["stalls"]) for r in rows) == (ITEMS if allowed else HOLDERS)


def test_the_advice_still_knows_every_blocked_item():
    ledger, _cfg = _ledger()
    assert sum(len(ln.stalls) for ln in ledger) == WAITING * ITEMS
