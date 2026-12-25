"""The near-clone and unreachable-code reports of `scripts/ci/code-size`."""

from __future__ import annotations

import pytest

from ddflow.services.codesize import clones, unused

ENTRY = "ddflow/surfaces/startup.py"
ENTRIES = ["ddflow.surfaces.startup:main"]

TWIN_A = """
def total_open(rows):
    out = 0
    for row in rows:
        if row.state == "open":
            out += row.size
    return out
"""
TWIN_B = """
def sum_live(items):
    '''A docstring does not make it another function.'''
    n = 0
    for item in items:  # nor does a comment
        if item.state == "live":
            n += item.size
    return n
"""


def test_functions_that_differ_only_in_names_and_literals_are_renamed_clones():
    [group] = clones.groups({"a.py": TWIN_A, "b.py": TWIN_B}, min_tokens=20)
    assert group.kind == "renamed"
    assert sorted(f.name for f in group.members) == ["sum_live", "total_open"]
    assert 0 < group.extra < sum(f.size for f in group.members)


def test_f_strings_that_differ_in_text_are_the_same_function_on_every_python():
    one = 'def a(x):\n    y = x.strip()\n    return f"hello {y} and {x}"\n'
    two = one.replace("def a", "def b").replace('f"hello {y} and {x}"', "f'bye {y}, {x}'")
    [group] = clones.groups({"a.py": one, "b.py": two}, min_tokens=10)
    assert group.kind == "renamed"


def test_a_small_difference_is_a_near_clone_and_a_different_function_is_neither():
    near = TWIN_B.replace("    return n\n", "    log(n)\n    return n\n")
    other = (
        "def parse(text):\n    return [p.strip() for p in text.split(',') if p and p[0] != '#']\n"
    )
    found = clones.groups(
        {"a.py": TWIN_A, "b.py": near, "c.py": other}, min_tokens=20, similarity=0.6
    )
    [group] = found
    assert group.kind == "near"
    assert {f.name for f in group.members} == {"total_open", "sum_live"}


def test_an_attribute_keeps_its_name_so_different_calls_do_not_match():
    changed = TWIN_B.replace("item.state", "item.kind").replace("item.size", "item.weight")
    assert clones.groups({"a.py": TWIN_A, "b.py": changed}, min_tokens=20) == []


def test_a_closure_is_not_reported_as_a_clone_of_the_function_holding_it():
    source = "def outer(a):\n    def inner(b):\n        return [x.y for x in b if x.z and x.w]\n    return inner\n"
    assert clones.groups({"a.py": source}, min_tokens=10, similarity=0.5) == []


def _report(sources: dict[str, str], outside=None, data=None, tests=None) -> set[tuple[str, str]]:
    sources.setdefault("ddflow/__init__.py", "")
    sources.setdefault("ddflow/surfaces/__init__.py", "")
    found = unused.report(sources, outside or {}, data or {}, tests or {}, ENTRIES)
    return {(f.kind, f.name) for f in found}


def test_what_only_dead_code_calls_is_dead_and_an_unimported_module_is_reported():
    found = _report(
        {
            ENTRY: "from ddflow import work\ndef main():\n    work.used()\n",
            "ddflow/work.py": "def used():\n    pass\ndef orphan():\n    helper()\ndef helper():\n    pass\n",
            "ddflow/nobody.py": "def used():\n    pass\n",
        }
    )
    assert found == {("function", "orphan"), ("function", "helper"), ("module", "ddflow.nobody")}


def test_lazy_registries_decorators_and_data_files_reach_code():
    found = _report(
        {
            ENTRY: (
                "from ddflow import ports\n"
                "def main():\n    ports.load()\n"
                "    importlib.import_module(f'ddflow.plugins.{ports.x}')\n"
            ),
            "ddflow/ports.py": (
                "PORTS.lazy('x', 'ddflow.impl:Adapter')\ndef load():\n    pass\n"
                "@registry.register\ndef hooked():\n    pass\n"
                "def by_table():\n    pass\n"
            ),
            "ddflow/impl.py": "class Adapter:\n    pass\n",
            "ddflow/plugins/__init__.py": "",
            "ddflow/plugins/one.py": "X = 1\n",
        },
        data={"ddflow/table.toml": 'run = "by_table"\n'},
    )
    assert found == set()


def test_a_re_export_and_an_all_list_are_not_a_use():
    found = _report(
        {
            ENTRY: "from ddflow import pkg\ndef main():\n    pkg.kept()\n    pkg.other_name()\n",
            "ddflow/pkg/__init__.py": (
                "from ddflow.core import _reexport\n"
                "_reexport.reexport(__name__, {'sub': ('kept', 'listed')})\n"
                "from .sub import aliased as other_name\n"
                "__all__ = ['kept', 'listed']\n"
            ),
            "ddflow/pkg/sub.py": (
                "def kept():\n    pass\ndef listed():\n    pass\ndef aliased():\n    pass\n"
            ),
        }
    )
    assert found == {("function", "listed")}


def test_scripts_are_roots_tests_are_not_and_an_unread_setting_is_reported():
    sources = {
        ENTRY: "from ddflow import config\ndef main():\n    config.Cfg().read_one\n",
        "ddflow/config.py": (
            "class Cfg:\n    read_one: int = knob(default=1)\n    never: int = knob(default=2)\n"
            "    by_script: int = knob(default=3)\n"
        ),
        "ddflow/tool.py": "def from_script():\n    pass\ndef from_test():\n    pass\n",
    }
    found = unused.report(
        sources | {"ddflow/__init__.py": "", "ddflow/surfaces/__init__.py": ""},
        {"scripts/x": "from ddflow import tool\ntool.from_script()\nprint(cfg.by_script)\n"},
        {},
        {"tests/test_x.py": "from ddflow.tool import from_test\n"},
        ENTRIES,
    )
    assert {(f.kind, f.name, f.tested) for f in found} == {
        ("function", "from_test", True),
        ("setting", "never", False),
    }


@pytest.mark.parametrize(
    "call",
    [
        "iter_modules(plugins.__path__)",
        "walk_packages(path=plugins.__path__)",
        "iter_modules(ddflow.plugins.__path__)",
        "iter_modules(d.plugins.__path__)",
    ],
)
def test_listing_another_package_reaches_its_modules(call):
    found = _report(
        {
            ENTRY: f"import ddflow as d\nfrom ddflow import plugins\ndef main():\n    pkgutil.{call}\n",
            "ddflow/plugins/__init__.py": "",
            "ddflow/plugins/one.py": "X = 1\n",
        }
    )
    assert found == set()


@pytest.mark.parametrize(
    "imported, listed", [("third.plugins", "third.plugins"), ("plugins as p", "p")]
)
def test_listing_a_foreign_package_of_the_same_last_name_reaches_nothing_of_ours(imported, listed):
    entry = f"import {imported}\ndef main():\n    pkgutil.iter_modules({listed}.__path__)\n"
    found = _report(
        {
            ENTRY: entry,
            "ddflow/plugins/__init__.py": "",
            "ddflow/plugins/one.py": "X = 1\n",
        }
    )
    assert ("module", "ddflow.plugins.one") in found


def test_an_entry_point_with_an_attribute_path_and_extras_is_a_root():
    sources = {
        "ddflow/__init__.py": "",
        "ddflow/cli.py": "class factory:\n    pass\ndef run():\n    pass\n",
    }
    for entry in ("ddflow.cli:factory.run [extra]", "ddflow.cli [extra]"):
        assert ("module", "ddflow.cli") not in {
            (f.kind, f.name) for f in unused.report(sources, {}, {}, {}, [entry])
        }
    assert unused.report(sources, {}, {}, {}, ["ddflow.cli:factory.run [extra]"]) == []


def test_what_an_f_string_computes_is_part_of_the_string_on_every_python():
    one = 'def a(x):\n    y = x.strip()\n    return f"{y}"\n'
    two = 'def b(x):\n    y = x.strip()\n    return f"{y.upper()}"\n'
    [group] = clones.groups({"a.py": one, "b.py": two}, min_tokens=10)
    assert group.kind == "renamed"


def test_a_name_keeps_every_definition_of_it_so_the_report_never_calls_live_code_dead():
    found = _report(
        {
            ENTRY: "from ddflow import a, b\ndef main():\n    a.run()\n",
            "ddflow/a.py": "def run():\n    pass\n",
            "ddflow/b.py": "def run():\n    pass\n",
        }
    )
    assert found == set()
