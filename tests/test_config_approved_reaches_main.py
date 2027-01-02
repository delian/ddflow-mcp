"""An approved setting reaches main, seen from the command line alone (B7b797e6873).

This file names no module of the repair, so it runs, and fails, on the code before it. The
conditions of the route are in `test_config_lands_on_main.py`."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import git
from test_approvals_mcp import person_approves

from ddflow.services import approval as AP

SETTINGS = ".ddflow/config.toml"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


def test_a_setting_the_operator_approved_is_on_main_and_not_left_uncommitted(repo: Path):
    installed_project(repo)
    edit = ("config", "review.max_rounds", "7", "--approval")
    _code, _out, err = run_cli(repo, *edit, "request", agent="lane-a")
    ask = re.search(r"approval (Q[0-9a-f]+)", err)[1]
    assert person_approves(repo, ask)[0] == 0
    code, out, err = run_cli(repo, *edit, ask, agent="lane-a")
    assert code == 0, out + err
    assert re.search(r"(?m)^max_rounds *= *7$", git(repo, "show", f"HEAD:{SETTINGS}"))
    assert not git(repo, "status", "--porcelain", "--", SETTINGS).strip()
