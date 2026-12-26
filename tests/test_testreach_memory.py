"""The import graph drops each syntax tree once it is read (B8f77e6375f).

It kept the trees of all 4207 Python files for a second loop. The garbage collector walked them again
and again while they grew: 20 of 30 CPU seconds, for every selection of tests.
"""

from __future__ import annotations

import ast
import gc
import weakref
from pathlib import Path

import pytest

from ddflow.services import testreach as TR


@pytest.fixture
def tree(tmp_path: Path) -> tuple[Path, list[str]]:
    files = {f"m{i}.py": f"import m{i + 1}\n" for i in range(20)}
    files["pkg/__init__.py"] = "from pkg.inner import thing\n"
    files["pkg/inner.py"] = "def thing():\n    pass\n"
    files["broken.py"] = "def (\n"
    # reads the package before the graph has come to it: the order must not matter
    files["a_user.py"] = "from pkg import thing\n"
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    return tmp_path, sorted(files)


def test_no_more_than_one_tree_is_kept(tree, monkeypatch) -> None:
    alive: list[weakref.ref] = []
    most = 0
    real = ast.parse

    def parse(*args, **kwargs):
        nonlocal most
        most = max(most, sum(ref() is not None for ref in alive))
        got = real(*args, **kwargs)
        alive.append(weakref.ref(got))
        return got

    monkeypatch.setattr(TR.ast, "parse", parse)
    TR.build(*tree, [])
    assert len(alive) > 20 and most <= 1


def test_the_collector_rests_while_the_graph_is_built(tree, monkeypatch) -> None:
    on: list[bool] = []
    real = TR._imports
    monkeypatch.setattr(TR, "_imports", lambda *a: on.append(gc.isenabled()) or real(*a))
    assert gc.isenabled()
    TR.build(*tree, [])
    assert on and not any(on)
    assert gc.isenabled(), "and works again afterwards"


def test_the_graph_is_whole_whatever_the_order_of_the_files(tree) -> None:
    root, files = tree
    graph = TR.build(root, files, [])
    assert graph.importers["m1"] == {"m0.py"} and graph.unparsed == ["broken.py"]
    assert graph.exports["pkg"] == {"pkg.inner": {"thing"}}
    assert graph.uses["a_user.py"] == {"pkg": {"thing"}}
    back = TR.build(root, files[::-1], [])
    assert (back.importers, back.exports, back.uses) == (graph.importers, graph.exports, graph.uses)
