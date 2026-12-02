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


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("pytest.ini", "[pytest]\naddopts = -x\n"),
        ("pytest.ini", "[pytest]\naddopts = -q\n    --exitfirst\n"),
        ("setup.cfg", "[tool:pytest]\naddopts = --maxfail=2\n"),
        ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = ["-q", "-x"]\n'),
    ],
)
def test_a_fail_fast_set_by_the_pytest_config_is_read(tmp_path, name: str, body: str) -> None:
    (tmp_path / name).write_text(body, encoding="utf-8")
    assert TS.configured_fail_fast(tmp_path) is True


def test_a_config_that_goes_on_and_an_environment_that_stops(tmp_path) -> None:
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -q -rA --maxfail=0\n")
    assert TS.configured_fail_fast(tmp_path) is False
    assert TS.configured_fail_fast(tmp_path, "-x") is True
    assert TS.configured_fail_fast(tmp_path / "missing") is False
