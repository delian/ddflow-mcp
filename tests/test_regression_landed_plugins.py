"""B-landed-check-misses-pytest-plugins: `bug fixed --landed` where today's conftest names a pytest plugin.

`pytest_plugins` names modules as text, so no import statement led the check to them: it placed the
conftest on the old commit without them, pytest broke off while it loaded them, and that counted as
the test failing on the fix."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _templates import installed_project
from conftest import run_cli
from test_bug_regression_verified import FAILS_FIRST, OK, REFUSED, _commit
from test_landed_later_test import TEST, _fix_then, _write

from ddflow import api
from ddflow.adapters import fs as FS
from ddflow.infra import worktree as W
from ddflow.services.gates import support_files
from ddflow.services.gates.regression_run import not_a_failure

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


def test_a_run_that_broke_off_before_the_fix_is_no_failure_there(repo):
    """The repair itself brought `newer`: with today's conftest pytest runs on the fix and breaks off on
    its parent, whether or not the test would fail there. This one would not."""
    passes_always = "def test_f():\n    assert True\n"
    plugin = "try:\n    import newer\nexcept ImportError:\n    raise SystemExit(1)\n"
    installed_project(repo)
    run_cli(repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest -q")
    run_cli(repo, "bug", "found", "--id", "B1", "--summary", "f returns 1")
    _commit(repo, "before")
    _write(repo, {"newer.py": "x = 1\n"})
    _commit(repo, "the repair")
    repair = W.rev(repo, "HEAD")
    later = {"conftest.py": CONFTEST, "tests/_order.py": plugin, "tests/test_f.py": passes_always}
    _write(repo, later)
    _commit(repo, "the test, later")
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == REFUSED, out.data


@pytest.mark.parametrize(
    ("ev", "failed"),
    [
        ({"summary": ["1 failed in 0.1s"]}, True),
        ({"summary": ["1 error in 0.1s"]}, False),
        ({"failed_tests": ["t::a"]}, True),
        ({"failed_tests": ["t::a"], "errored_tests": ["t::a"]}, False),
        ({"failed_tests": ["t::a", "t::b"], "errored_tests": ["t::a"]}, True),
        ({"failed_tests": ["t::a"], "errored_tests": ["t::a"], "failed_also": ["t::a"]}, True),
        ({}, False),
    ],
    ids=[
        "counted",
        "error counted",
        "named",
        "error named",
        "one of each",
        "then teardown",
        "none",
    ],
)
def test_only_a_failed_test_is_a_failure(ev, failed):
    """`failed_tests` names errors too (`flakes.failure_evidence`): under `-qq` no count tells them
    apart, and a fixture that could not run says nothing of the bug."""
    assert (not_a_failure({"exit": 1, **ev}, where="here") == "") is failed


@pytest.mark.parametrize("quiet", ["-q", "-qq"])
def test_a_fixture_that_needs_newer_code_does_not_hide_the_proof(repo, quiet):
    """The test only errors on the old commits with today's conftest, so it is tried without it."""
    fixture = "import pytest\n\n\n@pytest.fixture(autouse=True)\ndef _new():\n    import newer\n"
    later = {"newer.py": "x = 1\n", "conftest.py": fixture, "tests/test_f.py": FAILS_FIRST}
    repair = _fix_then(repo, later)
    run_cli(
        repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest {quiet}"
    )
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == OK, out.reason
    assert out.data["regression_verify"]["tests_placed"] == ["tests/test_f.py"]


@pytest.mark.parametrize("quiet", ["-q", "-qq"])
def test_a_test_that_really_fails_on_the_fix_is_not_tried_again(repo, quiet):
    """`-qq` prints no result line; the failed test is named all the same."""
    wrong = FAILS_FIRST.replace("== 2", "== 3")
    later = {
        "src.py": "def f():\n    return 3\n",
        "tests/test_f.py": wrong,
        "conftest.py": CONFTEST,
    }
    repair = _fix_then(repo, {**later, "tests/_order.py": PLUGIN})
    run_cli(
        repo, "config", "--set", "gate.unit_tests.command", f"{sys.executable} -m pytest {quiet}"
    )
    out = api.bug_fixed(repo, "B1", regression_test=TEST, landed=repair)
    assert out.exit == REFUSED and "does not pass on the fixed tree" in out.reason, out.reason


@pytest.mark.parametrize(
    "names",
    [
        "pytest_plugins = '_order'",
        "pytest_plugins = ('_order', 'pytester')",
        "pytest_plugins: list[str] = ['_order']",
        "pytest_plugins = []\nif True:\n    pytest_plugins += ['_order']",
        "_mine = ['_order']\npytest_plugins = _mine",
        "pytest_plugins = []\npytest_plugins.append('_order')",
        "globals()['pytest_plugins'] = ['_order']",
        "pytest_plugins = ['_order', 'pkg.odd-name']",
    ],
)
def test_a_plugin_is_found_however_the_conftest_names_it(tmp_path, names):
    _write(tmp_path, {"conftest.py": names + "\n", "tests/_order.py": "import _deep\n"})
    _write(tmp_path, {"tests/_deep.py": "", "tests/test_f.py": "", "src/_order.py": ""})
    odd = ["tests/pkg/odd-name.py"] if "odd" in names else []
    _write(tmp_path, dict.fromkeys(["tests/pkg/odd-name.py"], ""))
    placed = support_files(
        tmp_path, ["tests/test_f.py"], lambda rel: rel.startswith(("tests/", "conftest"))
    )
    assert placed == ["conftest.py", "tests/_deep.py", "tests/_order.py", *odd, "tests/test_f.py"]


def test_a_plugin_is_found_wherever_it_lies(tmp_path):
    """Which folder the conftest means shows only when it runs. Every file of the name counts, for one
    too many is the same on both trees; not in a hidden folder, as an environment is."""
    files = {
        "tests/conftest.py": "pytest_plugins = ['mine', 'kit.other']\n",
        "tests/lib/plugins/mine.py": "",
        "tests/mine.py": "",
        "shared/tests/mine/__init__.py": "",
        "shared/tests/kit/other.py": "",
        "tests/test_f.py": "",
    }
    _write(tmp_path, {**files, ".venv/tests/mine.py": "", "tests/other.py": "", "src/mine.py": ""})
    (tmp_path / "tests" / "deep" / "mine.py").mkdir(
        parents=True
    )  # a folder of that name is no file
    (tmp_path / "tests" / "lib" / "mine.py").symlink_to("gone.py")  # nor is a link to nothing
    placed = support_files(tmp_path, ["tests/test_f.py"], lambda rel: "tests/" in rel)
    assert placed == sorted(files)


def test_the_tree_is_walked_once_however_many_plugins_are_named(tmp_path, monkeypatch):
    names = ", ".join(f"'p{n}'" for n in range(6))
    text = f"pytest_plugins = [{names}]\n"
    _write(tmp_path, {f"tests/{'a/' * n}conftest.py": text for n in range(4)})
    _write(tmp_path, {"tests/a/a/a/test_f.py": "", "tests/p5.py": ""})
    walks, real = [], FS.walk
    monkeypatch.setattr(FS, "walk", lambda top, **k: walks.append(top) or real(top, **k))
    placed = support_files(tmp_path, ["tests/a/a/a/test_f.py"], lambda rel: True)
    assert "tests/p5.py" in placed and walks == [tmp_path]


def test_a_module_a_test_loads_by_name_stays_that_of_the_old_commit():
    """How a test of a fix IN the test files keeps the file it judges out of what is placed
    (tests/test_dead_knob_scan_count.py)."""
    root = Path(__file__).resolve().parents[1]
    placed = support_files(root, ["tests/test_dead_knob_scan_count.py"], lambda rel: "test" in rel)
    assert "tests/test_dead_knob_scan_count.py" in placed and "conftest.py" in placed
    assert "tests/test_ratchet_no_dead_knobs.py" not in placed
