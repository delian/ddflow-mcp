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
    says "store", or any receiver given a table name written as a literal; a name held in a
    variable is not seen) or ``open_store(...)``, the duplicate check's matcher."""
    out = []
    for n in ast.walk(ast.parse(path.read_text())):
        if not isinstance(n, ast.Call):
            continue
        if isinstance(n.func, ast.Name) and n.func.id == "open_store":
            out.append(n.lineno)
        if not isinstance(n.func, ast.Attribute):
            continue
        given = [*n.args[:1], *(k.value for k in n.keywords if k.arg == "table")]
        names_a_table = any(isinstance(a, ast.Constant) and a.value in TABLES for a in given)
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


def test_the_scan_sees_a_bare_open_store_and_a_table_given_by_keyword(tmp_path):
    """Both got past the scan (found in review): a call by plain name, and `table=` behind a
    positional argument. The plain ``store.search`` and ``m.open_store`` forms are held too."""
    table = sorted(TABLES)[0]
    probe = tmp_path / "dup.py"
    probe.write_text(
        f'open_store(p)\nindex.search("needle", table="{table}")\nx.search("n")\nstore.search("n")\nm.open_store(p)\n'
    )
    assert _searching_calls(probe) == [1, 2, 4, 5]
