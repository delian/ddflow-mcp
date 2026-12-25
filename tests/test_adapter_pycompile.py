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


def pycompile_cases(c) -> None:
    with tempfile.TemporaryDirectory() as d:
        _cases(c, Path(d))


def _cases(c, tmp: Path) -> None:
    (tmp / "m.py").write_text("X = 1\n")
    env = {"PYTHONPYCACHEPREFIX": str(tmp / "prefix"), "PATH": ""}
    got = c.warm(sys.executable, cwd=tmp, env=env, modules=("m", "no_such_mod"), timeout_s=120)
    assert got.compiled >= 1 and got.failed == 0 and not got.error
    assert got.missing == ("no_such_mod",)
    # No private prefix: nothing may be written beside the sources.
    venv = tmp / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(sys.executable)
    nowhere = {"PATH": "/nonexistent"}
    assert c.interpreter(["uv", "run", "pytest"], "pytest", tmp, nowhere) == str(venv / "python")
    # an interpreter the command names wins
    named = [sys.executable, "-m", "pytest"]
    assert c.interpreter(named, "pytest", tmp, nowhere) == sys.executable
    assert c.interpreter(["pytest"], "pytest", tmp / "empty", nowhere) is None
    bare = c.warm(sys.executable, cwd=tmp, env={"PATH": ""}, modules=("m",), timeout_s=120)
    assert bare.error and not bare.compiled
    gone = c.warm(str(tmp / "no-python"), cwd=tmp, env=env, modules=("m",), timeout_s=120)
    assert gone.error and not gone.compiled


def _real(monkeypatch):
    from ddflow.adapters.pycompile import DEFAULT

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


def test_a_result_that_cannot_be_read_is_an_error_not_a_crash(tmp_path):
    from ddflow.adapters.pycompile import DEFAULT

    _installed(tmp_path, "liar").write_text(
        "import os\nos.write(1, b'@@ddflow-warm@@ [not-json')\nos._exit(0)\n"
    )
    env = {
        "PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"),
        "PATH": "",
        "PYTHONPATH": str(tmp_path / "installed"),
    }
    got = DEFAULT.warm(
        sys.executable, cwd=_tree(tmp_path), env=env, modules=("liar",), timeout_s=120
    )
    assert got.error and not got.compiled, got


def test_the_interpreter_of_a_bare_runner_is_the_one_its_script_names(tmp_path):
    from ddflow.adapters.pycompile import DEFAULT

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    named = bin_dir / "python9"
    named.symlink_to(sys.executable)
    script = bin_dir / "pytest"
    script.write_text(f"#!{named}\n")
    script.chmod(0o755)
    venv = tmp_path / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(sys.executable)
    env = {"PATH": str(bin_dir)}
    assert DEFAULT.interpreter(["pytest", "-q"], "pytest", tmp_path, env) == str(named)
    # a wrapper runs the tree's virtualenv
    got = DEFAULT.interpreter(["uv", "run", "pytest"], "pytest", tmp_path, env)
    assert got == str(venv / "python")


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


def test_a_python_named_in_the_runners_arguments_is_not_the_interpreter(tmp_path):
    from ddflow.adapters.pycompile import DEFAULT

    words = ["pytest", "-k", sys.executable]
    assert DEFAULT.interpreter(words, "pytest", tmp_path, {"PATH": ""}) is None


def test_a_tree_file_named_like_a_standard_module_is_not_run_by_the_warm_up(tmp_path):
    tree = _tree(tmp_path)
    for name in ("ast", "json", "py_compile", "site"):
        (tree / f"{name}.py").write_text(f"open('ran-{name}', 'w').close()\n")
    env = {"PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"), "PATH": "", "PYTHONPATH": str(tree)}
    from ddflow.adapters.pycompile import DEFAULT

    got = DEFAULT.warm(sys.executable, cwd=tree, env=env, modules=("own",), timeout_s=120)
    assert got.compiled and not got.error, got
    assert not list(tree.glob("ran-*")), "the warm-up imported a tree file as its own helper"


def test_a_python_given_as_an_option_value_is_not_the_interpreter(tmp_path):
    from ddflow.adapters.pycompile import DEFAULT

    words = ["mywrap", "run", "--label", sys.executable, "pytest"]
    assert DEFAULT.interpreter(words, "pytest", tmp_path, {"PATH": ""}) is None


def test_python_word_takes_any_sequence_of_words():
    from ddflow.adapters.pycompile import python_word

    assert python_word(("uv", "run", "python", "-m", "pytest")) == 2


def test_a_wrapper_is_given_the_trees_virtualenv_or_nothing(tmp_path):
    """`poetry run python` runs a python of the wrapper's own choosing: PATH's `python` or the
    runner script's shebang is not it, and compiling for the wrong version helps nobody."""
    from ddflow.adapters.pycompile import DEFAULT

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("python", "python3"):
        (bin_dir / name).symlink_to(sys.executable)
    script = bin_dir / "pytest"
    script.write_text(f"#!{bin_dir / 'python'}\n")
    script.chmod(0o755)
    env = {"PATH": str(bin_dir)}
    words = ["poetry", "run", "python", "-m", "pytest"]
    assert DEFAULT.interpreter(words, "pytest", tmp_path, env) is None
    assert DEFAULT.interpreter(["uv", "run", "pytest"], "pytest", tmp_path, env) is None
    venv = tmp_path / ".venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(sys.executable)
    assert DEFAULT.interpreter(words, "pytest", tmp_path, env) == str(venv / "python")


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


@pytest.mark.parametrize(
    "payload", ['{"missing": null}', '{"compiled": 1e400}', '{"missing": "x.py"}']
)
def test_a_result_with_a_field_of_the_wrong_shape_is_an_error_not_a_crash(tmp_path, payload):
    from ddflow.adapters.pycompile import DEFAULT

    _installed(tmp_path, "forger2").write_text(
        f"import os\nos.write(1, b'@@ddflow-warm@@ ' + {payload.encode()!r})\nos._exit(1)\n"
    )
    env = {
        "PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"),
        "PATH": "",
        "PYTHONPATH": str(tmp_path / "installed"),
    }
    got = DEFAULT.warm(
        sys.executable, cwd=_tree(tmp_path), env=env, modules=("forger2",), timeout_s=120
    )
    assert got.error and not got.compiled, got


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


def test_the_fake_reads_a_command_the_way_the_port_says(tmp_path):
    fake = FakePyCompiler()
    env = {"PYTHONPYCACHEPREFIX": "p", "PATH": ""}
    assert fake.interpreter(["pytest", "-k", "python"], "pytest", tmp_path, env) is None
    python = fake.interpreter(["python", "-m", "pytest"], "pytest", tmp_path, env)
    assert not fake.warm(python, cwd=tmp_path, env=env, modules=(), timeout_s=1).error
    gone = str(tmp_path / "no-python")
    assert fake.warm(gone, cwd=tmp_path, env=env, modules=(), timeout_s=1).error


def test_a_result_with_no_error_text_is_no_error(tmp_path):
    from ddflow.adapters.pycompile import DEFAULT

    _installed(tmp_path, "nuller").write_text(
        'import os\nos.write(1, b\'@@ddflow-warm@@ {"compiled": 1, "error": null}\')\nos._exit(0)\n'
    )
    env = {
        "PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"),
        "PATH": "",
        "PYTHONPATH": str(tmp_path / "installed"),
    }
    got = DEFAULT.warm(
        sys.executable, cwd=_tree(tmp_path), env=env, modules=("nuller",), timeout_s=120
    )
    assert got.compiled == 1 and got.error == "", got


def test_a_project_folder_that_is_itself_the_package_is_the_tree(tmp_path):
    tree = tmp_path / "own_root"
    tree.mkdir()
    (tree / "__init__.py").write_text("open('ran', 'w').close()\n")
    env = {"PYTHONPYCACHEPREFIX": str(tmp_path / "prefix"), "PATH": "", "PYTHONPATH": str(tmp_path)}
    from ddflow.adapters.pycompile import DEFAULT

    got = DEFAULT.warm(sys.executable, cwd=tree, env=env, modules=("own_root",), timeout_s=120)
    assert got.compiled and not got.error, got
    assert not (tree / "ran").exists(), "the warm-up executed the project's own package"
