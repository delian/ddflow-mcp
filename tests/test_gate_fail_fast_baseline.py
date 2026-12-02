"""The gate path reads "stops at its first failure" as `testselect.fail_fast` does: the baseline
attribution of a truncated run must not call the first failure the only one."""

from __future__ import annotations

import pytest

from ddflow.api.gates import _execute as GE
from ddflow.services import testselect as TS


@pytest.mark.parametrize(
    "cmd", ["pytest -qx", "pytest -x", "pytest --maxfail=2", "pytest --exitfirst"]
)
def test_a_run_that_stops_early_is_fail_fast_on_the_gate_path(cmd: str) -> None:
    assert GE._fail_fast(cmd) is True and TS.fail_fast(cmd) is True


@pytest.mark.parametrize("cmd", ["pytest -q", "pytest --maxfail=0", "pytest -rx"])
def test_a_run_that_goes_on_is_not(cmd: str) -> None:
    assert GE._fail_fast(cmd) is False


def test_the_gate_path_has_no_reading_of_its_own() -> None:
    assert GE._fail_fast is TS.fail_fast
