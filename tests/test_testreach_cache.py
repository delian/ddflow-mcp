"""The import graph kept per file (`testreach.build`): the same graph with it as without."""

from __future__ import annotations

import json
from pathlib import Path

from ddflow.services import testreach as TR

_TREE = {
    "pkg/__init__.py": "from .a import one\n",
    "pkg/a.py": "one = 1\n",
    "pkg/b.py": "import pkg\nfrom . import a\nprint(pkg.one)\n",
    "tests/helper.py": "from pkg import one\n",
    "tests/test_b.py": "from helper import one\nimport pkg.b\n",
    "tests/test_bad.py": "def broken(:\n",
}


def _tree(root: Path, files: dict[str, str]) -> list[str]:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return sorted(files)


def _graph(root: Path, py: list[str]) -> tuple:
    g = TR.build(root, py, [])
    return g.importers, g.names, g.unparsed, g.exports, g.uses


def test_a_kept_graph_is_the_graph_and_parses_only_what_changed(tmp_path, monkeypatch) -> None:
    plain, kept = tmp_path / "plain", tmp_path / "kept"
    py = _tree(plain, _TREE)
    _tree(kept, _TREE)
    (kept / ".ddflow" / "local").mkdir(parents=True)
    parsed: list[str] = []
    real = TR._imports
    monkeypatch.setattr(TR, "_imports", lambda p, tree: parsed.append(p) or real(p, tree))
    want = _graph(plain, py)
    assert not (plain / ".ddflow").exists(), "a cache is never the reason a local layer is made"
    assert _graph(kept, py) == want and (kept / TR.GRAPH_CACHE).is_file()
    parsed.clear()
    assert _graph(kept, py) == want and parsed == []
    # one file changes: that one is parsed again, and the graph follows it
    (kept / "pkg/b.py").write_text("import pkg.a\n")
    (plain / "pkg/b.py").write_text("import pkg.a\n")
    parsed.clear()
    got = _graph(kept, py)
    assert parsed == ["pkg/b.py"]
    assert got == _graph(plain, py)


def test_a_new_package_or_a_damaged_file_drops_what_was_kept(tmp_path) -> None:
    py = _tree(tmp_path, _TREE)
    (tmp_path / ".ddflow" / "local").mkdir(parents=True)
    first = _graph(tmp_path, py)
    good = json.loads((tmp_path / TR.GRAPH_CACHE).read_text())
    entries = good["entries"]
    damaged = (
        '{"key": ',
        {"entries": None},
        {"entries": 7},
        {"entries": {key: [1] for key in entries}},
    )
    for bad in damaged:
        text = bad if isinstance(bad, str) else json.dumps({"key": good["key"], **bad})
        (tmp_path / TR.GRAPH_CACHE).write_text(text)
        assert _graph(tmp_path, py) == first, text[:60]
    # `pkg.sub` becomes a facade: what files take from it is judged again, not read back
    more = _TREE | {"pkg/sub/__init__.py": "x = 1\n", "pkg/b.py": "from pkg.sub import x\n"}
    py = _tree(tmp_path, more)
    assert _graph(tmp_path, py)[4]["pkg/b.py"] == {"pkg.sub": {"x"}}
