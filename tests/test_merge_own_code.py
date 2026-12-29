"""A merge that replaces ddflow's own code finishes on the code it began with
(B-merge-of-ddflow-itself-skips-post-merge-check).

`ddflow merge` run from the checkout it lands in loads modules after the landing (the post-merge
check, the event commit). Those were the new files beside the old ones already loaded: an
ImportError, exit 2, and a merge that had landed read as one that had not.
"""

import importlib
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_tree_guards import project  # noqa: F401  (a fixture)
from test_tree_guards_merge import _claimed, _merge

import ddflow.api.lifecycle  # noqa: F401  (`merge` of it is the function, not the module)

ROOT = Path(__file__).resolve().parent.parent

#: Land a change in this very package: what is loaded after it is a new, broken file.
LANDING = """
import sys
from pathlib import Path
import ddflow.api.lifecycle.merge
from ddflow.services import own_code as OC
repo = Path(sys.argv[1])
if sys.argv[2] == "loaded":
    OC.load_rest(repo)
for name in ("ci/runner", "ci/runner_stages", "ci/static_preflight", "eventcommit"):
    path = repo / "ddflow" / "services" / f"{name}.py"
    assert path.is_file(), path
    path.write_text("raise RuntimeError('a file of the other version')\\n")
from ddflow.services.ci import runner, runner_stages, static_preflight
from ddflow.services import eventcommit
print("finished")
"""


def _own_code():
    """Imported in the tests: without it they fail, and are not left out as uncollectable."""
    return importlib.import_module("ddflow.services.own_code")


@pytest.fixture(scope="module")
def _copy(tmp_path_factory) -> Path:
    at = tmp_path_factory.mktemp("own") / "src"
    shutil.copytree(ROOT / "ddflow", at / "ddflow", ignore=shutil.ignore_patterns("__pycache__"))
    for words in (["init", "-q"], ["add", "ddflow"]):
        subprocess.run(["git", *words], cwd=at, check=True, capture_output=True)
    return at


def _run(code: str, repo: Path, *args: str):
    """``code`` in a process that runs the ddflow of ``repo``."""
    env = {"PYTHONPATH": str(repo), "PYTHONDONTWRITEBYTECODE": "1", "PATH": "/usr/bin:/bin"}
    words = [sys.executable, "-P", "-c", code, str(repo), *args]
    return subprocess.run(words, env=env, capture_output=True, text=True, timeout=120, check=False)


@pytest.mark.parametrize(("how", "ends"), [("loaded", 0), ("as before", 1)])
def test_the_rest_of_a_merge_runs_on_the_code_it_began_with(_copy, tmp_path, how, ends):
    repo = tmp_path / "repo"
    shutil.copytree(_copy, repo)
    done = _run(LANDING, repo, how)
    assert done.returncode == ends, done.stderr[-800:]
    assert ("finished" in done.stdout) is (ends == 0)
    assert ends == 0 or "a file of the other version" in done.stderr


def test_a_merge_loads_the_rest_before_it_lands(project, monkeypatch):  # noqa: F811
    """At its very start: the checks before a landing and the wait for its turn take minutes, and
    what another merge lands meanwhile would be the other version."""
    _claimed(project, "off", {"pkg/mod.py": "A = 2\n"})
    module, order = sys.modules["ddflow.api.lifecycle.merge"], []

    def noted(name: str):
        real = getattr(module, name)
        monkeypatch.setattr(module, name, lambda *a, **k: order.append(name) or real(*a, **k))

    for name in ("_load", "before_landing", "_land_in_turn"):
        noted(name)
    seen = []
    monkeypatch.setattr(
        _own_code(), "load_rest", lambda repo, _say: seen.append(Path(repo)) or order.append("load")
    )
    out, _said, _before = _merge(project)
    assert out.exit == 0, out.reason
    assert order[0] == "load" and order.count("load") == 1, order
    assert {"_load", "before_landing", "_land_in_turn"} <= set(order)
    assert seen[0].resolve() == project.resolve()


def test_a_project_that_is_not_ddflow_loads_nothing(tmp_path, monkeypatch):
    OC = _own_code()
    monkeypatch.setattr(OC.importlib, "import_module", lambda n: pytest.fail(f"loaded {n}"))
    assert OC.load_rest(tmp_path) == []


BROKEN = """
import sys
from pathlib import Path
from ddflow.services import own_code as OC
repo, name, breaks = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
assert name not in sys.modules, "it is loaded already: this would test nothing"
at = repo.joinpath(*name.split("."))
at = at / "__init__.py" if at.is_dir() else at.with_suffix(".py")
text = at.read_text()
at.write_text(breaks + "\\n")
said = []
print("LEFT OUT", name in OC.load_rest(repo, said.append), any(name in line for line in said))
at.write_text(text)  # the landing repairs it
try:
    __import__(name)
    print("the repaired file was loaded")
except ImportError:
    print("it stayed out")
print("others loaded", "ddflow.services.ci.static_preflight" in sys.modules)
"""


@pytest.mark.parametrize("name", ["ddflow.services.eventcommit", "ddflow.services.swarm"])
@pytest.mark.parametrize(
    "breaks", ["import ddflow.services.never_there", "raise Exception('x')", "raise SystemExit(3)"]
)
def test_a_module_the_landing_repairs_is_not_loaded_from_it(_copy, tmp_path, name, breaks):
    """However it is broken, and a package too: the merge goes on, it may be the repair."""
    repo = tmp_path / "repo"
    shutil.copytree(_copy, repo)
    done = _run(BROKEN, repo, name, breaks)
    assert done.returncode == 0, done.stderr[-800:]
    assert done.stdout.splitlines()[-3:] == [
        "LEFT OUT True True", "it stayed out", "others loaded True",
    ], done.stdout  # fmt: skip


REEXPORTED = """
import sys
from pathlib import Path
from ddflow.services import ci as CI
from ddflow.services import own_code as OC
repo, how = Path(sys.argv[1]), sys.argv[2]
assert "ddflow.services.ci.main" not in sys.modules, "it is loaded already"
at = repo / "ddflow" / "services" / "ci" / "main.py"
text = at.read_text()
at.unlink() if how == "missing" else at.write_text("import ddflow.services.never_there\\n")
OC.load_rest(repo)
at.write_text(text)  # the landing brings it
for _ in range(2):
    try:
        CI.main_command
        print("the new file was loaded")
    except (ImportError, AttributeError):
        print("it stayed out")
import json, ddflow.services.ci.runner  # what is loaded, and what is not ours, goes on
import wave
print("others import")
"""


@pytest.mark.parametrize("how", ["broken", "missing"])
def test_a_name_a_package_loads_when_asked_stays_out_too(_copy, tmp_path, how):
    """`core._reexport` tries a halted import again, and a file that was not there has no name."""
    repo = tmp_path / "repo"
    shutil.copytree(_copy, repo)
    done = _run(REEXPORTED, repo, how)
    assert done.stdout.splitlines() == ["it stayed out", "it stayed out", "others import"], (
        done.stdout + done.stderr[-800:]
    )


INSIDE = """
import sys
from pathlib import Path
from ddflow.services import own_code as OC
before = len(sys.modules)
print(OC.load_rest(Path(sys.argv[2])), "ddflow.services.ci.static_preflight" in sys.modules)
"""


def test_code_that_only_lies_in_the_project_is_not_replaced(_copy, tmp_path):
    """A linked worktree, or a virtual environment in the project: git does not track it there."""
    project_ = tmp_path / "project"
    shutil.copytree(_copy, project_ / ".venv" / "src")
    subprocess.run(["git", "init", "-q"], cwd=project_, check=True)
    done = _run(INSIDE, project_ / ".venv" / "src", str(project_))
    assert done.stdout.strip() == "[] False", done.stdout + done.stderr[-800:]


HALTED = """
import sys
from pathlib import Path
from ddflow.services import ci as CI
from ddflow.services import own_code as OC
name = "ddflow.services.ci.main"
assert name not in sys.modules, "it is loaded already"
sys.modules[name] = None  # what an import that was interrupted leaves
print(name in OC.load_rest(Path(sys.argv[1])), callable(CI.main_command))
"""


def test_a_module_whose_import_was_interrupted_is_loaded_before_the_landing(_copy, tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(_copy, repo)
    done = _run(HALTED, repo)
    assert done.stdout.strip() == "False True", done.stdout + done.stderr[-800:]


@pytest.mark.parametrize(
    ("answer", "replaces"),
    [((0, "ddflow/__init__.py"), True), ((0, ""), False), ((128, ""), True), ((-1, ""), True)],
    ids=["tracked", "not tracked", "git failed", "git did not run"],
)
def test_only_a_plain_no_of_git_means_that_the_code_stays(monkeypatch, answer, replaces):
    OC, (code, out) = _own_code(), answer
    said = SimpleNamespace(ok=code == 0, code=code, out=out, unavailable=code < 0)
    monkeypatch.setattr(OC.W, "git", lambda *_a, **_k: said)
    assert OC._replaces_this_code(ROOT) is replaces


RELOADED = """
import importlib, sys
from pathlib import Path
from ddflow.services import own_code as OC
repo, name = Path(sys.argv[1]), sys.argv[2]
loaded = importlib.import_module(name)
OC.load_rest(repo)
Path(loaded.__file__).write_text("NEW = True\\n")
try:
    importlib.reload(loaded)
except ImportError:
    print("refused")
print(importlib.import_module(name) is loaded, hasattr(loaded, "NEW"))
"""


@pytest.mark.parametrize("name", ["ddflow", "ddflow.api", "ddflow.services.eventcommit"])
def test_a_loaded_module_is_not_read_again_from_the_new_file(_copy, tmp_path, name):
    """The package itself, a package in it and a module."""
    repo = tmp_path / "repo"
    shutil.copytree(_copy, repo)
    done = _run(RELOADED, repo, name)
    assert done.stdout.split() == ["refused", "True", "False"], done.stdout + done.stderr[-800:]


def test_every_module_is_found_without_running_one():
    import pkgutil

    import ddflow

    walked = pkgutil.walk_packages(ddflow.__path__, "ddflow.")
    known = {m.name for m in walked if not m.name.endswith("__main__")}
    assert set(_own_code()._modules()) == known


def test_the_merge_says_what_it_could_not_load_and_lands(project, monkeypatch):  # noqa: F811
    _claimed(project, "off", {"pkg/mod.py": "A = 2\n"})
    monkeypatch.setattr(
        _own_code(), "load_rest", lambda _repo, say: say("NOTE: a module is broken")
    )
    out, said, _before = _merge(project)
    assert out.exit == 0 and "NOTE: a module is broken" in said, (out.reason, said)
