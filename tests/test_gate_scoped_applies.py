"""Which gate commands take a suite scope (Bgate-suite-no-scope)."""

from __future__ import annotations

import pytest

from ddflow.services.gates import scoped as GS
from ddflow.services.gates.defs import GateDef


@pytest.mark.parametrize(
    ("gid", "command", "scoped"),
    [
        ("unit_tests", "pytest -q", True),
        ("ci", "make check", True),
        ("my_tests", "pytest tests/test_a.py", True),
        ("unit_tests", "ddflow ci run", False),
        ("unit_tests", "true", False),
        ("fast_tests", "pytest", True),
        ("fast_tests", "make test", True),
        ("lint", "cargo check", False),
        ("commit", "git commit -m pytest-skip", False),
        ("lint", "ruff check .", False),
    ],
)
def test_which_commands_take_a_scope(gid, command, scoped):
    assert GS.applies(GateDef(id=gid, title=gid, command=command)) is scoped
