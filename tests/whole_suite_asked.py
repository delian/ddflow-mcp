"""For tests that drive the unit_tests gate's machinery with a stand-in command.

A gate runs the project's command whole only when somebody asks for it
(B-unit-tests-gate-defaults-to-whole-suite), and such a test must see its command run. Importing
the fixture is the asking, for that one file; which command a gate picks unasked is tested in
tests/test_gate_never_starts_whole_suite.py.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def whole_suite_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """`[gates].unit_tests_scope = "full"` for this process and the CLI runs it starts."""
    monkeypatch.setenv("DDFLOW_GATES_UNIT_TESTS_SCOPE", "full")
