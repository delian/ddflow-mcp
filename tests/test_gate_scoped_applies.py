"""Which gate commands take a suite scope (Bgate-suite-no-scope)."""

from __future__ import annotations

import pytest

from ddflow.config import Config
from ddflow.services.gates import scoped as GS
from ddflow.services.gates.defs import GateDef


@pytest.mark.parametrize(
    ("gid", "command", "scoped"),
    [
        ("unit_tests", "pytest -q", True),
        ("my_tests", "pytest tests/test_a.py", False),  # not named in [ci].suite_scope_gates
        ("ci", "make check", True),
        ("unit_tests", "ddflow ci run", False),
        ("unit_tests", "true", False),
        ("lint", "ruff check .", False),
    ],
)
def test_which_commands_take_a_scope(gid, command, scoped):
    assert GS.applies(GateDef(id=gid, title=gid, command=command), Config()) is scoped


def test_a_projects_own_suite_gate_is_named_by_the_knob():
    cfg = Config()
    cfg.ci.suite_scope_gates = [*cfg.ci.suite_scope_gates, "my_tests"]
    assert GS.applies(GateDef(id="my_tests", title="t", command="pytest -q"), cfg)


def test_the_owner_of_two_lookalike_paths_differs_and_a_lone_surrogate_does_not_raise(tmp_path):
    gate = GateDef(id="unit_tests", title="t", command="pytest -q")
    odd, lookalike = tmp_path / "\udc80", tmp_path / "\\udc80"
    assert GS.owner_of(gate, odd) != GS.owner_of(gate, lookalike)
    assert GS.owner_of(gate, tmp_path / "a") == GS.owner_of(gate, tmp_path / "a")
