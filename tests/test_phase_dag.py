"""The phase dependency DAG: edges, mutual pairs, cycles, implied order (FOC-phase-order).

A phase's ``needs`` orders phases; a cycle in it is a mutual phase dependency that can
never order anything. The falsifier of resolving those is ``phase_cycles`` returning a
cycle, so the assertion that matters most here is that a mutual pair is *found* — a
check that silently returned nothing while two phases each waited on the other would
pass with the bug still in the plan. Edges to non-phase ids (a task a finished phase
needs, or a stray ``B-gap-*``) are phase-level noise and are dropped from the DAG.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.core.model import State, fold
from ddflow.core.progress import mutual_phase_pairs, phase_cycles, phase_edges, phase_layers
from ddflow.infra.log import EventLog


def _state(repo) -> State:
    return fold(EventLog(repo, "t").read_all(), strict=False)


def test_a_mutual_pair_is_an_edge_each_way_and_a_two_cycle(repo):
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P-a", "--title", "a", "--needs", "P-b", "--allow-unknown-needs")
    run_cli(repo, "phase", "add", "P-b", "--title", "b", "--needs", "P-a")
    st = _state(repo)
    assert phase_edges(st)["P-a"] == ["P-b"]
    assert phase_edges(st)["P-b"] == ["P-a"]
    assert mutual_phase_pairs(st) == [("P-a", "P-b")]
    assert ["P-a", "P-b", "P-a"] in phase_cycles(st)


def test_a_three_phase_ring_is_a_cycle_but_not_a_pair(repo):
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P-a", "--title", "a", "--needs", "P-c", "--allow-unknown-needs")
    run_cli(repo, "phase", "add", "P-b", "--title", "b", "--needs", "P-a")
    run_cli(repo, "phase", "add", "P-c", "--title", "c", "--needs", "P-b")
    st = _state(repo)
    assert mutual_phase_pairs(st) == []
    assert ["P-a", "P-c", "P-b", "P-a"] in phase_cycles(st)


def test_an_acyclic_dag_layers_dependency_first(repo):
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P-a", "--title", "a")
    run_cli(repo, "phase", "add", "P-d", "--title", "d")
    run_cli(repo, "phase", "add", "P-b", "--title", "b", "--needs", "P-a")
    run_cli(repo, "phase", "add", "P-c", "--title", "c", "--needs", "P-a,P-b")
    st = _state(repo)
    assert phase_cycles(st) == []
    assert phase_layers(st) == [["P-a", "P-d"], ["P-b"], ["P-c"]]


def test_a_cycle_places_the_cycle_and_what_waits_on_it_as_one_final_layer(repo):
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P-a", "--title", "a", "--needs", "P-b", "--allow-unknown-needs")
    run_cli(repo, "phase", "add", "P-b", "--title", "b", "--needs", "P-a")
    run_cli(repo, "phase", "add", "P-c", "--title", "c", "--needs", "P-a")
    st = _state(repo)
    # C is not on the P-a <-> P-b cycle, but it waits on P-a which can never finish, so
    # nothing has an order: the trailing layer is the cyclic remainder (not a proceed-now
    # rank), and phase_cycles names the cycle a caller checks first.
    assert phase_cycles(st) == [["P-a", "P-b", "P-a"]]
    assert phase_layers(st) == [["P-a", "P-b", "P-c"]]


def test_duplicate_needs_do_not_double_count_a_pair(repo):
    run_cli(repo, "init")
    run_cli(
        repo, "phase", "add", "P-a", "--title", "a", "--needs", "P-b,P-b", "--allow-unknown-needs"
    )
    run_cli(repo, "phase", "add", "P-b", "--title", "b", "--needs", "P-a")
    st = _state(repo)
    assert phase_edges(st)["P-a"] == ["P-b"]
    assert mutual_phase_pairs(st) == [("P-a", "P-b")]


def test_an_edge_to_a_non_phase_id_is_dropped_from_the_dag(repo):
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P-a", "--title", "a")
    run_cli(repo, "task", "add", "G1", "--title", "gap", "--phase", "P-a", "--globs", "g.py")
    run_cli(repo, "phase", "add", "P-b", "--title", "b", "--needs", "P-a,G1")
    st = _state(repo)
    # G1 is a task, not a phase: it sequences nothing at the phase level, so it is not an edge.
    assert phase_edges(st)["P-b"] == ["P-a"]
    assert mutual_phase_pairs(st) == []
    assert phase_cycles(st) == []
