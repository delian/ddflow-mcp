"""B-landed-check-misses-pytest-plugins: `bug fixed --landed` where today's conftest names a pytest plugin.

`pytest_plugins` names modules as text, so no import statement led the check to them: it placed the
conftest on the old commit without them, pytest broke off while it loaded them, and that counted as
the test failing on the fix."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_bug_regression_verified import FAILS_FIRST, OK, REFUSED
from test_landed_later_test import TEST, _fix_then, _write

from ddflow import api
from ddflow.services.gates import support_files

CONFTEST = (
    "import sys\nfrom pathlib import Path\n\n"
    "sys.path.insert(0, str(Path(__file__).resolve().parent / 'tests'))\n"
    "nested = False\n"
    "pytest_plugins = [] if nested else ['_order']\n"
)
#: A plugin that does something the test needs, so that it matters that it is there.
PLUGIN = "import pytest\n\n\n@pytest.fixture\ndef two():\n    return 2\n"
USES_IT = FAILS_FIRST.replace("def test_f():", "def test_f(two):").replace("== 2", "== two")


def test_a_plugin_the_conftest_names_is_placed_with_it(repo):
    later = {"conftest.py": CONFTEST, "tests/_order.py": PLUGIN, "tests/test_f.py": USES_IT}
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=_fix_then(repo, later))
    assert out.exit == OK, out.reason
    assert out.data["regression_verified"] == "verified", out.data
    assert out.data["regression_verify"]["tests_placed"] == sorted(later)


@pytest.mark.parametrize(
    "plugin",
    ["import newer\n", "try:\n    import newer\nexcept ImportError:\n    raise SystemExit(1)\n"],
    ids=["exit 4", "exit 1, as older versions of pytest end"],
)
def test_a_plugin_that_needs_newer_code_does_not_hide_the_proof(repo, plugin):
    """The old commit has no `newer`: the test is tried without today's conftest. Exit 1 alone is no
    failed test: a pytest that broke off says it too, and names no verdict."""
    later = {
        "newer.py": "x = 1\n",
        "conftest.py": CONFTEST,
        "tests/_order.py": plugin,
        "tests/test_f.py": FAILS_FIRST,
    }
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=_fix_then(repo, later))
    assert out.exit == OK, out.reason
    assert out.data["regression_verify"]["tests_placed"] == ["tests/test_f.py"]


def test_a_test_that_really_fails_on_the_fix_is_not_tried_again(repo):
    wrong = FAILS_FIRST.replace("== 2", "== 3")
    later = {
        "src.py": "def f():\n    return 3\n",
        "tests/test_f.py": wrong,
        "conftest.py": CONFTEST,
    }
    later["tests/_order.py"] = PLUGIN
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=_fix_then(repo, later))
    assert out.exit == REFUSED and "does not pass on the fixed tree" in out.reason, out.reason


@pytest.mark.parametrize(
    "names",
    [
        "pytest_plugins = '_order'",
        "pytest_plugins = ('_order', 'pytester')",
        "pytest_plugins: list[str] = ['_order']",
        "pytest_plugins = []\nif True:\n    pytest_plugins += ['_order']",
    ],
)
def test_a_plugin_is_found_however_the_conftest_names_it(tmp_path, names):
    _write(tmp_path, {"conftest.py": names + "\n", "tests/_order.py": "import _deep\n"})
    _write(tmp_path, {"tests/_deep.py": "", "tests/test_f.py": "", "src/_order.py": ""})
    placed = support_files(
        tmp_path, ["tests/test_f.py"], lambda rel: rel.startswith(("tests/", "conftest"))
    )
    assert placed == ["conftest.py", "tests/_deep.py", "tests/_order.py", "tests/test_f.py"]


def test_a_plugin_in_a_folder_the_conftest_puts_on_the_path_is_found(tmp_path):
    """Below the conftest, where no test file lies. Every file of the name counts: which one pytest
    takes depends on the order of the path, and one too many is the same on both trees."""
    path = "sys.path.insert(0, str(Path(__file__).parent / 'lib' / 'plugins'))\n"
    files = {
        "tests/conftest.py": f"import sys\nfrom pathlib import Path\n{path}pytest_plugins = ['mine']\n",
        "tests/lib/plugins/mine.py": "",
        "tests/lib/elsewhere/mine.py": "",
        "tests/mine.py": "",
        "tests/test_f.py": "",
    }
    _write(tmp_path, files)
    placed = support_files(tmp_path, ["tests/test_f.py"], lambda rel: rel.startswith("tests/"))
    assert placed == sorted(set(files) - {"tests/lib/elsewhere/mine.py"})


def test_a_module_a_test_loads_by_name_stays_that_of_the_old_commit():
    """How a test of a fix IN the test files keeps the file it judges out of what is placed
    (tests/test_dead_knob_scan_count.py)."""
    root = Path(__file__).resolve().parents[1]
    placed = support_files(root, ["tests/test_dead_knob_scan_count.py"], lambda rel: "test" in rel)
    assert "tests/test_ratchet_no_dead_knobs.py" not in placed
