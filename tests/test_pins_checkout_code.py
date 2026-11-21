"""Bc1b60506aa: `pins regenerate --check` on a checkout must run the checkout's own ddflow
code, not the running interpreter's installed ddflow.

`{python}` in a recipe argv is this interpreter. An installed ddflow's `-m ddflow.views.X` /
`-m pytest` commands then import the installed package rather than the tree being checked, so
a plain clone of main verified the primary's pins instead of its own. The checkout's source is
pinned on PYTHONPATH ahead of the inherited entries, so the checkout wins even under `-P`
(safe path), which is how an installed command runs -- it never puts the current directory
first."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import pins as PN


@pytest.fixture(autouse=True)
def _outside_xdist(monkeypatch):
    """A regeneration refuses to run in an xdist worker, which is where this suite runs."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)


def _checkout(tmp_path: Path) -> tuple[Path, str]:
    """A checkout holding a recognizable `ddflow` package, and the disk-writing check code."""
    checkout = tmp_path / "checkout"
    (checkout / "ddflow").mkdir(parents=True)
    (checkout / "ddflow" / "__init__.py").write_text('TAG = "CHECKOUT"\n')
    (checkout / ".ddflow").mkdir()
    code = (
        "import sys, ddflow; open('which.txt', 'w').write(ddflow.TAG); "
        "sys.exit(0 if ddflow.TAG == 'CHECKOUT' else 1)"
    )
    (checkout / ".ddflow" / "pins.toml").write_text(
        '[[pin]]\nname = "which"\nfiles = ["which.txt"]\n'
        'check = ["{python}", "-P", "-c", "' + code + '"]\n'
        'regen = ["{python}", "-P", "-c", "' + code + '"]\n'
    )
    return checkout, code


def test_a_check_runs_the_checkouts_ddflow_not_the_installed_one(tmp_path: Path, monkeypatch):
    checkout, _ = _checkout(tmp_path)
    installed = tmp_path / "installed"
    (installed / "ddflow").mkdir(parents=True)
    (installed / "ddflow" / "__init__.py").write_text('TAG = "INSTALLED"\n')
    monkeypatch.setenv("PYTHONPATH", str(installed))
    rep = PN.regenerate(checkout, Config(), check=True)
    assert not rep.pins[0].stale, rep.pins[0].output
    assert (checkout / "which.txt").read_text() == "CHECKOUT"


def test_a_check_runs_the_checkouts_ddflow_when_pythonpath_is_unset(tmp_path: Path, monkeypatch):
    checkout, _ = _checkout(tmp_path)
    monkeypatch.delenv("PYTHONPATH", raising=False)  # a plain clone: {python} alone decides
    rep = PN.regenerate(checkout, Config(), check=True)
    # the checkout's code ran: the interpreter's own ddflow has no TAG to write and would
    # make the check read stale, not current.
    assert not rep.pins[0].stale, rep.pins[0].output
    assert (checkout / "which.txt").read_text() == "CHECKOUT"
