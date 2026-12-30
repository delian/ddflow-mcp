"""The `PyCompiler` port: one set of cases against the default adapter and the shipped fake.

`CONFORMANCE` is read by the generic contract test (tests/test_ports_contract.py).
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from ddflow.adapters.fakes.pycompile import FakePyCompiler
from ddflow.adapters.pycompile import DEFAULT


def pycompile_cases(c) -> None:
    with tempfile.TemporaryDirectory() as d:
        _cases(c, Path(d))


def _cases(c, tmp: Path) -> None:
    (tmp / "m.py").write_text("X = 1\n")
    env = {"PYTHONPYCACHEPREFIX": str(tmp / "prefix"), "PATH": ""}
    got = c.warm(sys.executable, cwd=tmp, env=env, modules=("m", "no_such_mod"), timeout_s=120)
    assert got.compiled >= 1 and got.failed == 0 and not got.error
    assert got.missing == ("no_such_mod",)
    assert got.tag == sys.implementation.cache_tag, "for which Python it compiled"
    assert c.held(tmp / "prefix").get(got.tag, 0) == got.compiled and not c.held(tmp / "nowhere")
    again = c.warm(sys.executable, cwd=tmp, env=env, modules=("m",), timeout_s=120)
    assert again.compiled and c.held(tmp / "prefix")[got.tag] == got.compiled, "the same files"
    (tmp / "b").mkdir()
    (tmp / "b" / "m.py").write_text("X = 2\n")
    other = c.warm(sys.executable, cwd=tmp / "b", env=env, modules=("m",), timeout_s=120)
    assert other.compiled and c.held(tmp / "prefix")[got.tag] == got.compiled + 1, "one more file"
    # No private prefix: nothing may be written beside the sources.
    bare = c.warm(sys.executable, cwd=tmp, env={"PATH": ""}, modules=("m",), timeout_s=120)
    assert bare.error and not bare.compiled
    gone = c.warm(str(tmp / "no-python"), cwd=tmp, env=env, modules=("m",), timeout_s=120)
    assert gone.error and not gone.compiled


def _real(monkeypatch):
    return DEFAULT


CONFORMANCE = {"PyCompiler": {"real": _real, "cases": pycompile_cases}}


def test_the_default_adapter_passes_the_pycompile_cases(tmp_path, monkeypatch):
    _cases(_real(monkeypatch), tmp_path)
    assert list((tmp_path / "prefix").rglob("m.*.pyc")) and not list(
        tmp_path.glob("**/__pycache__")
    )


def test_the_fake_passes_the_pycompile_cases():
    pycompile_cases(FakePyCompiler())


def _tree(tmp_path: Path) -> Path:
    (tmp_path / "tree").mkdir(exist_ok=True)
    (tmp_path / "tree" / "own.py").write_text("X = 1\n")
    return tmp_path / "tree"


def _installed(tmp_path: Path, name: str) -> Path:
    """A module outside the tree: the warm-up imports it."""
    (tmp_path / "installed").mkdir(exist_ok=True)
    return tmp_path / "installed" / f"{name}.py"


def test_marked_noise_from_an_imported_module_neither_crashes_nor_replaces_the_result(tmp_path):
    from ddflow.adapters.pycompile import DEFAULT

    _installed(tmp_path, "noisy").write_text(
        "import sys\nsys.stdout.write('@@ddflow-warm@@ not-json\\nno newline ')\n"
    )
    env = {
        "PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"),
        "PATH": "",
        "PYTHONPATH": str(tmp_path / "installed"),
    }
    got = DEFAULT.warm(
        sys.executable, cwd=_tree(tmp_path), env=env, modules=("noisy",), timeout_s=120
    )
    assert got.compiled >= 1 and not got.error, got


def test_what_an_import_leaves_for_interpreter_exit_cannot_replace_the_result(tmp_path):
    from ddflow.adapters.pycompile import DEFAULT

    _installed(tmp_path, "forger").write_text(
        "import atexit\n"
        'atexit.register(print, \'@@ddflow-warm@@ {"compiled": 999, "error": "forged"}\')\n'
    )
    env = {
        "PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"),
        "PATH": "",
        "PYTHONPATH": str(tmp_path / "installed"),
    }
    got = DEFAULT.warm(
        sys.executable, cwd=_tree(tmp_path), env=env, modules=("forger",), timeout_s=120
    )
    assert 0 < got.compiled < 999 and not got.error, got


def test_a_warm_up_past_its_time_is_an_error(tmp_path):
    from ddflow.adapters.pycompile import DEFAULT

    env = {"PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"), "PATH": ""}
    got = DEFAULT.warm(sys.executable, cwd=tmp_path, env=env, modules=("json",), timeout_s=0.001)
    assert got.error and not got.compiled, got


def _warm(tmp_path: Path, python: str, cwd: Path, *modules: str):
    from ddflow.adapters.pycompile import DEFAULT

    env = {
        "PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"),
        "PATH": "",
        "PYTHONPATH": str(tmp_path / "installed"),
    }
    return DEFAULT.warm(python, cwd=cwd, env=env, modules=modules, timeout_s=120)


def test_a_tree_below_the_interpreters_prefix_is_still_the_tree(tmp_path):
    """`/usr/bin/python3` with the project under /usr: its modules are not "installed"."""
    venv = tmp_path / "v"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    tree = venv / "src"
    (tree / "pkg").mkdir(parents=True)
    (tree / "pkg" / "__init__.py").write_text("")
    (tree / "pkg" / "used.py").write_text("open('ran', 'w').close()\n")
    got = _warm(tmp_path, str(venv / "bin" / "python"), tree, "pkg.used")
    assert got.compiled >= 2 and not got.error and not got.missing, got
    assert not (tree / "ran").exists(), "the warm-up executed code of the tree"


def test_an_installed_module_cannot_pull_the_tree_into_the_warm_up(tmp_path):
    _installed(tmp_path, "plugin").write_text("import own\n")
    tree = _tree(tmp_path)
    (tree / "own.py").write_text("open('ran', 'w').close()\n")
    got = _warm(tmp_path, sys.executable, tree, "plugin")
    assert not got.error, got
    assert not (tree / "ran").exists(), "an installed module's import ran code of the tree"


def test_a_missing_submodule_of_a_tree_package_is_named(tmp_path):
    tree = _tree(tmp_path)
    (tree / "pkg").mkdir()
    (tree / "pkg" / "__init__.py").write_text("")
    (tree / "pkg" / "there.py").write_text("")
    got = _warm(tmp_path, sys.executable, tree, "pkg.there", "pkg.typo", "own")
    assert got.missing == ("pkg.typo",), got


def test_a_sitecustomize_of_the_tree_is_not_run_by_the_warm_up(tmp_path):
    """`PYTHONPATH=.`: interpreter start-up would import it before any guard of the child."""
    from ddflow.adapters.pycompile import DEFAULT

    tree = _tree(tmp_path)
    (tree / "sitecustomize.py").write_text("open('ran', 'w').close()\n")
    env = {"PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"), "PATH": "", "PYTHONPATH": str(tree)}
    got = DEFAULT.warm(sys.executable, cwd=tree, env=env, modules=("json",), timeout_s=120)
    assert got.compiled and not got.error, got
    assert not (tree / "ran").exists(), "the warm-up ran the tree's sitecustomize"


def test_a_tree_file_named_like_a_standard_module_is_not_run_by_the_warm_up(tmp_path):
    tree = _tree(tmp_path)
    for name in ("ast", "json", "py_compile", "site"):
        (tree / f"{name}.py").write_text(f"open('ran-{name}', 'w').close()\n")
    env = {"PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"), "PATH": "", "PYTHONPATH": str(tree)}
    from ddflow.adapters.pycompile import DEFAULT

    got = DEFAULT.warm(sys.executable, cwd=tree, env=env, modules=("own",), timeout_s=120)
    assert got.compiled and not got.error, got
    assert not list(tree.glob("ran-*")), "the warm-up imported a tree file as its own helper"


def test_a_tree_below_the_base_prefix_cannot_stand_in_for_the_childs_own_imports(tmp_path):
    """`/usr/bin/python3` and a tree at /usr/src/app on PYTHONPATH: a path prefix is not the
    library. The base prefix is widened to the filesystem root to reproduce it here."""
    from ddflow.adapters import pycompile

    tree = _tree(tmp_path)
    (tree / "ast.py").write_text("open('ran', 'w').close()\n")
    env = {"PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"), "PATH": "", "PYTHONPATH": str(tree)}
    driver = f"import sys; sys.base_prefix = '/'; exec({pycompile._CHILD!r})"
    subprocess.run([sys.executable, "-S", "-c", driver, "@@", "own"], cwd=tree, env=env, check=True)
    assert not (tree / "ran").exists(), "a tree file was imported as the child's own helper"


def test_a_virtualenv_at_the_project_root_leaves_the_project_the_tree(tmp_path):
    tree = tmp_path / "app"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tree)], check=True)
    (tree / "own.py").write_text("open('ran', 'w').close()\n")
    got = _warm(tmp_path, str(tree / "bin" / "python"), tree, "own")
    assert got.compiled and not got.error, got
    assert not (tree / "ran").exists(), "the warm-up executed code of the tree"


def test_the_child_writes_no_bytecode_of_its_own_without_a_private_prefix(tmp_path):
    from ddflow.adapters.pycompile import DEFAULT

    tree = _tree(tmp_path)
    (tree / "sitecustomize.py").write_text("X = 1\n")
    venv = tmp_path / "v"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    site = next(venv.glob("lib/*/site-packages"))
    (site / "sitecustomize.py").write_text("X = 1\n")
    env = {"PATH": ""}
    got = DEFAULT.warm(str(venv / "bin" / "python"), cwd=tree, env=env, modules=(), timeout_s=120)
    assert got.error and not list(venv.rglob("*.pyc")) and not list(tree.rglob("*.pyc"))


def test_a_project_at_the_filesystem_root_is_still_the_tree():
    """`HERE` must not become `//`: every source would read as installed."""
    import os
    import types

    from ddflow.adapters.pycompile import _CHILD

    line = next(ln for ln in _CHILD.splitlines() if ln.startswith("HERE ="))
    # A stand-in for `os`: the real module is the whole test process's.
    at_root = types.SimpleNamespace(path=os.path, sep=os.sep, getcwd=lambda: "/")
    scope = {"os": at_root}
    cwd = os.getcwd()
    exec(line, scope)
    assert scope["HERE"] == "/"
    assert os.getcwd() == cwd, "the test must not move the test process"


def test_the_fake_takes_a_bare_name_as_found_on_path(tmp_path):
    fake = FakePyCompiler()
    env = {"PYTHONPYCACHEPREFIX": "p", "PATH": ""}
    assert not fake.warm("python", cwd=tmp_path, env=env, modules=(), timeout_s=1).error
    gone = str(tmp_path / "no-python")
    assert fake.warm(gone, cwd=tmp_path, env=env, modules=(), timeout_s=1).error


def test_a_project_folder_that_is_itself_the_package_is_the_tree(tmp_path):
    tree = tmp_path / "own_root"
    tree.mkdir()
    (tree / "__init__.py").write_text("open('ran', 'w').close()\n")
    env = {"PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"), "PATH": "", "PYTHONPATH": str(tmp_path)}
    from ddflow.adapters.pycompile import DEFAULT

    got = DEFAULT.warm(sys.executable, cwd=tree, env=env, modules=("own_root",), timeout_s=120)
    assert got.compiled and not got.error, got
    assert not (tree / "ran").exists(), "the warm-up executed the project's own package"


@pytest.mark.parametrize(
    "result",
    ["[not-json", '{"missing": null}', '{"compiled": 1e400}', '{"missing": "x.py"}'],
)
def test_a_result_that_cannot_be_read_is_an_error_not_a_crash(result):
    from ddflow.adapters.pycompile import _read_result

    got = _read_result(f"noise@@m@@ {result}\n", "@@m@@ ", 0, "")
    assert got.error and not got.compiled, got


def test_a_result_with_no_error_text_is_no_error():
    from ddflow.adapters.pycompile import _read_result

    got = _read_result('@@m@@ {"compiled": 1, "error": null}\n', "@@m@@ ", 0, "")
    assert got.compiled == 1 and got.error == "", got


def test_an_imported_module_cannot_write_the_result_for_the_child(tmp_path):
    """The mark is new for every run and gone from `sys.argv` before anything is imported."""
    from ddflow.adapters.pycompile import DEFAULT

    _installed(tmp_path, "nuller").write_text(
        "import os, sys\n"
        "mark = sys.argv[1] if len(sys.argv) > 1 else '@@ddflow-warm@@ '\n"
        "os.write(1, (mark + '{\"compiled\": 1}').encode())\nos._exit(0)\n"
    )
    env = {
        "PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"),
        "PATH": "",
        "PYTHONPATH": str(tmp_path / "installed"),
    }
    got = DEFAULT.warm(
        sys.executable, cwd=_tree(tmp_path), env=env, modules=("nuller",), timeout_s=120
    )
    assert got.error and not got.compiled, got


def test_a_package_linked_into_the_tree_is_the_tree(tmp_path):
    """`tree/pkg -> /elsewhere/pkg` is the project's code, wherever its files sit."""
    tree = _tree(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "__init__.py").write_text("open('ran', 'w').close()\n")
    (tree / "linked").symlink_to(tmp_path / "elsewhere")
    env = {"PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"), "PATH": ""}
    from ddflow.adapters.pycompile import DEFAULT

    got = DEFAULT.warm(sys.executable, cwd=tree, env=env, modules=("linked",), timeout_s=120)
    assert got.compiled and not got.error, got
    assert not (tree / "ran").exists(), "the warm-up executed a linked package of the tree"


def test_the_fake_resolves_a_relative_interpreter_from_the_given_folder(tmp_path):
    (tmp_path / "only_here" / "bin").mkdir(parents=True)
    (tmp_path / "only_here" / "bin" / "python").write_text("")
    env = {"PYTHONPYCACHEPREFIX": "p"}
    fake = FakePyCompiler()
    got = fake.warm("only_here/bin/python", cwd=tmp_path, env=env, modules=(), timeout_s=1)
    assert not got.error, got


def test_compiled_files_are_counted_by_the_python_that_reads_them(tmp_path):
    names = ["a.cpython-311.pyc", "b.cpython-311.opt-1.pyc", "c.cpython-314-pytest-9.2.0.pyc"]
    names += ["d.pypy39-pp73.pyc", "f.cpython-314t.pyc", "old.pyc", "e.cpython-314.py"]
    for name in names:
        (tmp_path / "deep").mkdir(exist_ok=True)
        (tmp_path / "deep" / name).touch()
    assert DEFAULT.held(tmp_path) == {
        "cpython-311": 2,
        "cpython-314": 1,
        "pypy39-pp73": 1,
        "cpython-314t": 1,
    }
