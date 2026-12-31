"""What a new command breaks most often, checked for every item (B302dfa4c6a).

A command joins the tool table by being declared, and every start by being imported, so no import a test
makes leads to the change. ddflow_away reached main (111e7b07b7) with an argument nobody described and
one module too many in a full start, and ci had passed: `test_mcp.py` and `test_import_budget.py` were in
no selection, and both together are too dear to run for everybody. These are their two checks alone, about
ten seconds. The cheap tests that walk the whole table run when a command changes (`GOVERNS`)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_import_budget as budget
from test_import_budget import proj  # noqa: F401 -- a fixture, used by name
from test_mcp import (  # noqa: F401 -- the walk over every tool's schema, run here for every item
    test_every_tool_has_a_valid_schema_and_a_real_description,
)

from ddflow.config import Config
from ddflow.services import ci_scope
from ddflow.services import testselect as TS

ALWAYS = True  # reached through the command table and the start itself, never by an import

ROOT = Path(__file__).resolve().parents[1]
#: Where a command or a tool is declared.
DECLARING = ("ddflow/surfaces/declared/away.py", "ddflow/surfaces/tools/families.py")
#: The cheap tests that walk every command or tool.
WALKERS = (
    "tests/test_cli_mcp_parity_reverse.py",
    "tests/test_compat_aliases.py",
    "tests/test_declared_families.py",
    "tests/test_help.py",
    "tests/test_mcp_refusal_shape.py",
    "tests/test_mcp_tool_tiers.py",
)


@pytest.mark.parametrize("name", ["--help", "list", "gate status"])
def test_one_start_of_each_kind_stays_under_its_module_ceiling(proj, name):  # noqa: F811
    budget.test_a_start_imports_no_more_modules_than_its_ceiling(proj, name)


def test_the_three_starts_stand_for_their_kinds():
    """One ceiling per kind, and of the full starts `gate status` loads most (1619 modules on 2026-12-31,
    the next 1597; the light ones and the reading ones are alike). A ceiling of its own for one command
    would need that command here."""
    rows = budget.CEILINGS["modules"]
    for one, kind in (
        ("--help", budget.LIGHT),
        ("list", budget.READ),
        ("gate status", budget.FULL),
    ):
        assert {rows[n] for n in kind} == {rows[one]}


def test_every_item_runs_this_file():
    assert "tests/test_new_command_guards.py" in ci_scope.always_tests(Config.load(ROOT), ROOT)


@pytest.mark.parametrize("changed", DECLARING)
def test_a_changed_command_selects_every_cheap_walker(changed):
    assert (ROOT / changed).is_file()
    assert set(TS.governed(ROOT, [changed], list(WALKERS))) == set(WALKERS)
    assert not TS.governed(ROOT, ["ddflow/services/quota.py"], list(WALKERS))
