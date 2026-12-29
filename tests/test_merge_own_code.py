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

import pytest
from test_tree_guards import project  # noqa: F401  (a fixture)
from test_tree_guards_merge import _claimed, _merge

import ddflow.api.lifecycle  # noqa: F401  (`merge` of it is the function, not the module)

ROOT = Path(__file__).resolve().parent.parent

#: Land a change in this very package: every module not loaded yet is a new, broken file.
LANDING = """
import sys
from pathlib import Path
import ddflow.api.lifecycle.merge
from ddflow.services import own_code as OC
repo = Path(sys.argv[1])
if sys.argv[2] == "loaded":
    OC.load_rest(repo)
for path in (repo / "ddflow").rglob("*.py"):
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
    _claimed(project, "off", {"pkg/mod.py": "A = 2\n"})
    module = sys.modules["ddflow.api.lifecycle.merge"]
    order, real = [], module._land_in_turn
    monkeypatch.setattr(
        _own_code(), "load_rest", lambda repo, _say: order.append(("load", Path(repo))) or []
    )
    monkeypatch.setattr(
        module, "_land_in_turn", lambda *a, **k: order.append(("land", None)) or real(*a, **k)
    )
    out, _said, _before = _merge(project)
    assert out.exit == 0, out.reason
    assert [what for what, _ in order] == ["load", "land"]
    assert order[0][1].resolve() == project.resolve()


def test_a_project_that_is_not_ddflow_loads_nothing(tmp_path, monkeypatch):
    OC = _own_code()
    monkeypatch.setattr(OC.importlib, "import_module", lambda n: pytest.fail(f"loaded {n}"))
    assert OC.load_rest(tmp_path) == []


BROKEN = """
import sys
from pathlib import Path
from ddflow.services import own_code as OC
repo = Path(sys.argv[1])
at = repo / "ddflow" / "services" / "eventcommit.py"
text = at.read_text()
at.write_text("import ddflow.services.never_there\\n")
said = []
out = OC.load_rest(repo, said.append)
at.write_text(text)  # the landing repairs it
print("SAID", out, said)
try:
    import ddflow.services.eventcommit
    print("the repaired file was loaded")
except ImportError as exc:
    print("STAYED OUT", exc)
"""


def test_a_module_the_landing_repairs_is_not_loaded_from_it(_copy, tmp_path):
    """It is of the other version, however it loads. The merge goes on: it may be the repair."""
    repo = tmp_path / "repo"
    shutil.copytree(_copy, repo)
    done = _run(BROKEN, repo)
    assert done.returncode == 0, done.stderr[-800:]
    assert "STAYED OUT" in done.stdout and "was loaded" not in done.stdout, done.stdout
    said = done.stdout.partition("SAID ")[2].splitlines()[0]
    assert "ddflow.services.eventcommit" in said and "never_there" in said


def test_the_merge_says_what_it_could_not_load_and_lands(project, monkeypatch):  # noqa: F811
    _claimed(project, "off", {"pkg/mod.py": "A = 2\n"})
    monkeypatch.setattr(
        _own_code(), "load_rest", lambda _repo, say: say("NOTE: a module is broken")
    )
    out, said, _before = _merge(project)
    assert out.exit == 0 and "NOTE: a module is broken" in said, (out.reason, said)
