"""A test stands as near to a change as its nearest import of it (B-recall-replay-red-hidden-by-xdist-skip)."""

from __future__ import annotations

from pathlib import Path

from ddflow.services import testreach as TR

#: `api` passes on what its package `api.done` offers; `done` is changed.
TREE = {
    "api/__init__.py": "from .done import done\n",
    "api/done/__init__.py": "from .finish import done\n",
    "api/done/finish.py": "def done(): ...\n",
    "tests/test_direct.py": "import api\nfrom api.done import finish\napi.done(finish)\n",
    "tests/test_through.py": "import api\napi.done()\n",
}


def _reached(root: Path, changed: list[str]) -> dict[str, int]:
    for name, text in TREE.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    graph = TR.build(root, sorted(TREE), changed)
    return {f: hops for f, (_, hops) in TR.reach(graph, changed, {}).files.items()}


def test_a_direct_import_counts_although_a_package_was_met_first(tmp_path):
    """`api/__init__.py` sorts before the test, and noted it one step further than it is."""
    assert _reached(tmp_path, ["api/done/__init__.py"])["tests/test_direct.py"] == 1


def test_a_test_that_only_uses_the_package_stays_one_step_further(tmp_path):
    assert _reached(tmp_path, ["api/done/__init__.py"])["tests/test_through.py"] == 2
