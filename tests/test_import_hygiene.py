"""B-skills-yaml-dep: PyYAML is a runtime dependency for skills ONLY, imported lazily.

D-unify-deps-r2: ddflow's own configuration stays TOML; importing ddflow and running the
hot commands must not load yaml (startup and memory footprint belong to the performance
phase, lazy loading is its method).
"""

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ALWAYS = True  # scans the whole package source: no import closure reaches it (Bf3cadcc85c)

ROOT = Path(__file__).resolve().parents[1]


def _probe(code):
    env = {k: v for k, v in os.environ.items() if not k.endswith("_NUM_THREADS")}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip().splitlines()[-1]


def test_pyyaml_is_a_declared_runtime_dependency_and_allowlisted():
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "dependencies"
    ]
    names = {re.split(r"[<>=!~;\[ ]", d, maxsplit=1)[0].strip().lower() for d in deps}
    assert "pyyaml" in names
    allow = (ROOT / "scripts/ci/deps-allowlist.py").read_text(encoding="utf-8")
    assert '"pyyaml"' in allow
    packaging = (ROOT / "tests/test_packaging.py").read_text(encoding="utf-8")
    assert '"pyyaml"' in packaging


def test_importing_ddflow_and_the_cli_does_not_import_yaml():
    code = (
        "import sys; import ddflow; from ddflow.surfaces import cli; "
        "import ddflow.mcpshim.shim; print('yaml' in sys.modules)"
    )
    assert _probe(code) == "False"


def test_version_runs_without_importing_yaml():
    code = (
        "import sys; from ddflow.surfaces import cli\n"
        "try:\n    cli.main(['--version'])\nexcept SystemExit:\n    pass\n"
        "print('yaml' in sys.modules)"
    )
    assert _probe(code) == "False"


def test_version_does_not_import_api_or_declared_surfaces():
    code = (
        "import runpy, sys\n"
        "sys.argv = ['ddflow', '--version']\n"
        "try:\n"
        "    runpy.run_module('ddflow', run_name='__main__')\n"
        "except SystemExit:\n"
        "    pass\n"
        "loaded = [name for name in sys.modules if name.startswith('ddflow.api') "
        "or name.startswith('ddflow.surfaces.declared')]\n"
        "print(len(loaded))"
    )
    assert int(_probe(code)) == 0


def test_no_ddflow_module_imports_yaml_at_module_level():
    top = re.compile(r"^(import yaml|from yaml\b)", re.M)
    offenders = [
        str(p.relative_to(ROOT))
        for p in (ROOT / "ddflow").rglob("*.py")
        if top.search(p.read_text(encoding="utf-8"))
    ]
    assert offenders == [], f"module-level yaml import (must be lazy): {offenders}"


def test_yaml_is_importable_where_skills_need_it():
    assert _probe("import yaml; print(yaml.safe_load('a: 1')['a'])") == "1"
