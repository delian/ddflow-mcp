"""B50a14f2239: a test that declares GOVERNS for a changed path is never cut by the file budget.

e6f5677fdd added a module under ddflow/api/lifecycle/; tests/test_lifecycle_layout.py declares that
it governs that folder and failed on it, but it was one of the 545 files cut at the 100-file budget,
so ci and unit_tests ended partial with no failure and main went red.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.services import testselect as TS

GUARD = 'GOVERNS = ("pkg/area/**",)\n\n\ndef test_layout():\n    pass\n'


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """pkg/area/new.py, 6 direct importers of it, 4 guards of the folder and one of another."""
    files = {
        "pkg/__init__.py": "",
        "pkg/area/__init__.py": "",
        "pkg/area/new.py": "A = 1\n",
        **{f"tests/test_zz_layout{n}.py": GUARD for n in range(4)},
        "tests/test_zz_other.py": GUARD.replace("pkg/area", "pkg/elsewhere"),
        **{f"tests/test_i{n}.py": "import pkg.area.new\n" for n in range(6)},
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    return tmp_path


def _select(tree: Path, budget: int, changed=("pkg/area/new.py",)) -> TS.Selection:
    listed = [str(p.relative_to(tree)) for p in tree.rglob("*.py")]
    return TS.select(
        tree, "main", max_files=budget, changed=list(changed), listed=listed,
        idents={}, membership=[], phrases={},
    )  # fmt: skip


GUARDS = {f"tests/test_zz_layout{n}.py" for n in range(4)}


@pytest.mark.parametrize("budget", [1, 2, 3])
def test_every_guard_of_a_changed_folder_runs_whatever_the_budget(tree, budget):
    """More guards than the budget: the ones past it were cut like any other test."""
    sel = _select(tree, budget)
    ran, cut = {t.path for t in sel.tests}, {t.path for t in sel.cut}
    assert GUARDS <= ran and not ran & cut
    assert len(ran | cut) == 10  # nothing is lost: run or named as cut


def test_a_guard_of_another_folder_is_not_selected(tree):
    sel = _select(tree, 2)
    assert "tests/test_zz_other.py" not in {t.path for t in [*sel.tests, *sel.cut]}


def test_the_bound_still_cuts_everything_else(tree):
    assert {t.path for t in _select(tree, 2).tests} == GUARDS


def test_this_repositorys_layout_guard_survives_the_change_that_broke_it():
    root = Path(__file__).resolve().parents[1]
    listed = TS._listed(root)
    if listed is None:
        pytest.skip("no git checkout to list")
    sel = TS.select(
        root, "HEAD", max_files=5, hub_importers=100, changed=["ddflow/api/lifecycle/merge_pins.py"],
        listed=listed, idents={}, membership=[], phrases={},
    )  # fmt: skip
    assert "tests/test_lifecycle_layout.py" in {t.path for t in sel.tests}
