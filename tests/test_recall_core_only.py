"""Nothing outside the search core asks a `Store` to search on its own.

Split from test_recall_callers.py (B7e74212d77): only this scan has to run for every change; the
behaviour tests there are reached through their imports, and at ~227 serial s under load they
took the guard tier over `[ci].guard_budget_s`.
"""

from __future__ import annotations

import ast
from pathlib import Path

from ddflow.infra.store import RECALL_SOURCES

ALWAYS = True  # scans the whole package source: no import closure reaches it (Bf3cadcc85c)

TABLES = {t for t, _, _ in RECALL_SOURCES}
ROOT = Path(__file__).resolve().parents[1] / "ddflow"


def _searching_calls(path: Path) -> list[int]:
    """The lines of ``path`` that call ``.search(...)`` on a store (a name or a call that
    says "store", or any receiver given a table name) or ``open_store(...)``, the duplicate check's matcher."""
    out = []
    for n in ast.walk(ast.parse(path.read_text())):
        if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
            continue
        first = (
            n.args[0] if n.args else next((k.value for k in n.keywords if k.arg == "table"), None)
        )
        names_a_table = isinstance(first, ast.Constant) and first.value in TABLES
        on_a_store = "store" in ast.unparse(n.func.value).lower()
        if (
            n.func.attr == "search" and (on_a_store or names_a_table)
        ) or n.func.attr == "open_store":
            out.append(n.lineno)
    return out


#: The only modules that may reach the index: the store, the core and the matcher itself.
HOMES = {"infra/store.py", "services/searchcore/indexed.py", "services/similar.py"}


def test_nothing_outside_the_core_asks_a_store_to_search_on_its_own():
    callers = {}
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel in HOMES:
            continue
        if lines := _searching_calls(path):
            callers[rel] = lines
    assert callers == {}
